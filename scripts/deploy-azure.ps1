param(
    [Parameter(Mandatory = $true)]
    [string] $ResourceGroup,

    [Parameter(Mandatory = $true)]
    [string] $ContainerAppName,

    [Parameter(Mandatory = $true)]
    [string] $AcrName,

    [string] $ImageRepository = "rag-system",
    [string] $Tag = (Get-Date -Format "yyyyMMdd-HHmmss"),
    [string] $ContainerName,
    [switch] $EnableLocalEmbeddings
)

$ErrorActionPreference = "Stop"

function Invoke-AzJson {
    param([string[]] $Arguments)

    $output = & az @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI command failed: az $($Arguments[0])"
    }
    return ($output -join "`n") | ConvertFrom-Json
}

function Invoke-CheckedCommand {
    param(
        [string] $Program,
        [string[]] $Arguments,
        [string] $Action
    )

    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Action failed with exit code $LASTEXITCODE."
    }
}

foreach ($tool in @("az", "docker")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "$tool is required. Install it, then run this script again."
    }
}

Invoke-CheckedCommand -Program "az" -Arguments @("account", "show", "--output", "none") -Action "Azure sign-in check"

$query = "properties.{containers:template.containers[].{name:name,volumeMounts:volumeMounts,dataDir:env[?name=='DATA_DIR']},volumes:template.volumes,targetPort:configuration.ingress.targetPort,revisionMode:configuration.activeRevisionsMode,minReplicas:template.scale.minReplicas,registries:configuration.registries[].server}"
$app = Invoke-AzJson -Arguments @(
    "containerapp", "show",
    "--name", $ContainerAppName,
    "--resource-group", $ResourceGroup,
    "--query", $query,
    "--output", "json"
)

$containers = @($app.containers)
if ($containers.Count -eq 0) {
    throw "No containers were found in Container App '$ContainerAppName'."
}
if (-not $ContainerName) {
    if ($containers.Count -gt 1) {
        throw "This app has multiple containers. Re-run with -ContainerName set to the RAG container name."
    }
    $targetContainer = $containers[0]
    $ContainerName = $targetContainer.name
} else {
    $targetContainer = $containers | Where-Object { $_.name -eq $ContainerName } | Select-Object -First 1
    if (-not $targetContainer) {
        throw "Container '$ContainerName' was not found in '$ContainerAppName'."
    }
}

if ([int] $app.targetPort -ne 8000) {
    throw "Container App ingress targets port '$($app.targetPort)'; this image listens on port 8000. Align the ingress target port before deploying."
}
if ($app.revisionMode -eq "Labels") {
    throw "This app uses labels revision mode. Update its revision label routing manually before deploying."
}
if ($null -ne $app.minReplicas -and [int] $app.minReplicas -gt 1) {
    throw "This app requires at least $($app.minReplicas) replicas. The RAG app's local SQLite/Chroma data requires a single replica."
}

$dataDir = "/app/data"
if (@($targetContainer.dataDir).Count -gt 0 -and $targetContainer.dataDir[0].value) {
    $dataDir = [string] $targetContainer.dataDir[0].value
}
$dataDir = $dataDir.TrimEnd("/")

$azureFileVolumeNames = @($app.volumes | Where-Object {
    $_.storageType -in @("AzureFile", "NfsAzureFile")
} | ForEach-Object { $_.name })
$persistentDataMountFound = $false
foreach ($mount in @($targetContainer.volumeMounts)) {
    if ($mount.volumeName -notin $azureFileVolumeNames) { continue }
    $mountPath = ([string] $mount.mountPath).TrimEnd("/")
    if (-not $mountPath) { continue }
    if ($dataDir -eq $mountPath -or $dataDir.StartsWith("$mountPath/", [StringComparison]::Ordinal)) {
        $persistentDataMountFound = $true
        break
    }
}
if (-not $persistentDataMountFound) {
    throw "No Azure Files mount covers DATA_DIR '$dataDir'. The app stores its Chroma/SQLite data there; add or correct the persistent mount before deploying."
}

$loginServer = & az acr show --name $AcrName --query loginServer --output tsv
if ($LASTEXITCODE -ne 0 -or -not $loginServer) {
    throw "Could not read Azure Container Registry '$AcrName'. Check its name, subscription, and access."
}
if (@($app.registries) -notcontains $loginServer) {
    throw "Container App '$ContainerAppName' is not configured to pull from '$loginServer'. Use its configured registry or set up registry access first."
}

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$image = "${loginServer}/${ImageRepository}:${Tag}"

Write-Host "Building $image"
$dockerBuildArguments = @("build", "--platform", "linux/amd64")
if ($EnableLocalEmbeddings) {
    $dockerBuildArguments += @("--build-arg", "INSTALL_LOCAL_EMBEDDINGS=true")
}
$dockerBuildArguments += @("--tag", $image, $repoRoot)
Invoke-CheckedCommand -Program "docker" -Arguments $dockerBuildArguments -Action "Docker build"
Invoke-CheckedCommand -Program "az" -Arguments @("acr", "login", "--name", $AcrName) -Action "ACR login"
Invoke-CheckedCommand -Program "docker" -Arguments @("push", $image) -Action "Image push"
Invoke-CheckedCommand -Program "az" -Arguments @(
    "containerapp", "update",
    "--name", $ContainerAppName,
    "--resource-group", $ResourceGroup,
    "--container-name", $ContainerName,
    "--image", $image,
    "--max-replicas", "1",
    "--output", "none"
) -Action "Container App image update"

if ($app.revisionMode -eq "Multiple") {
    Invoke-CheckedCommand -Program "az" -Arguments @(
        "containerapp", "ingress", "traffic", "set",
        "--name", $ContainerAppName,
        "--resource-group", $ResourceGroup,
        "--revision-weight", "latest=100",
        "--output", "none"
    ) -Action "Latest revision traffic update"
}

$fqdn = & az containerapp show --name $ContainerAppName --resource-group $ResourceGroup --query properties.configuration.ingress.fqdn --output tsv
if ($LASTEXITCODE -eq 0 -and $fqdn) {
    Write-Host "Deployment submitted: https://$fqdn"
} else {
    Write-Host "Deployment submitted to Container App '$ContainerAppName'."
}
