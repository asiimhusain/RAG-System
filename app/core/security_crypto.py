"""Authenticated local encryption and non-destructive offline backup/restore."""
from __future__ import annotations
import base64
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from contextlib import contextmanager
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

KEY_NAMES={"OPENAI_API_KEY","OPENAI_API_KEY_2","JINA_API_KEY","JINA_API_KEY_2","PINECONE_API_KEY","ELEVENLABS_API_KEY","SARVAM_API_KEY","KNOWLEDGE_GITHUB_TOKEN","KNOWLEDGE_GOOGLE_DRIVE_TOKEN","KNOWLEDGE_GOOGLE_REFRESH_TOKEN","KNOWLEDGE_GOOGLE_CLIENT_SECRET"}
MAGIC=b"RAGBACKUP1"
LOCK_NAME=".rag-offline.lock"

def vault_read(path,key):
    path=Path(path)
    if not path.exists():return {}
    if not key:raise ValueError("Vault key required")
    value=json.loads(Fernet(key.encode()).decrypt(path.read_bytes()))
    if not isinstance(value,dict) or any(k not in KEY_NAMES or not isinstance(v,str) for k,v in value.items()):raise ValueError("Invalid vault contents")
    return value

def vault_write(path,key,values):
    if not key or any(k not in KEY_NAMES for k in values):raise ValueError("Invalid vault configuration")
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    sealed=Fernet(key.encode()).encrypt(json.dumps(values).encode())
    fd,temp=tempfile.mkstemp(dir=path.parent,prefix=".vault-")
    try:
        with os.fdopen(fd,"wb") as f:f.write(sealed);f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)

def seal_payload(payload,key):
    return "enc:v1:"+Fernet(key.encode()).encrypt(payload.encode()).decode() if key else payload

def unseal_payload(payload,key):
    if not payload.startswith("enc:v1:"):return payload
    if not key:raise ValueError("Encrypted queue payload requires the vault key.")
    return Fernet(key.encode()).decrypt(payload[7:].encode()).decode()

@contextmanager
def offline_lock(directory):
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    with (directory/LOCK_NAME).open("a+b") as lock:
        if lock.seek(0,2)==0:lock.write(b"0");lock.flush()
        lock.seek(0)
        try:
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:raise RuntimeError("Database is in use; stop the RAG server first.") from exc
        try:yield
        finally:
            lock.seek(0)
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(),fcntl.LOCK_UN)

def derive(password,salt):
    if len(password)<12:raise ValueError("Use a backup passphrase of at least 12 characters.")
    return hashlib.pbkdf2_hmac("sha256",password.encode(),salt,600000,dklen=32)

class EncryptedWriter:
    def __init__(self,out,encryptor):self.out=out;self.encryptor=encryptor;self.offset=0
    def write(self,data):
        self.out.write(self.encryptor.update(data));self.offset+=len(data);return len(data)
    def tell(self):return self.offset
    def seek(self,*args):raise OSError("Streaming archive is not seekable")
    def flush(self):self.out.flush()

def backup_db(directory,output,password,exclude=()):
    directory=Path(directory).resolve(strict=True);output=Path(output).resolve()
    if output==directory or directory in output.parents:raise ValueError("Choose an output outside the live database directory.")
    if output.exists():raise FileExistsError("Backup destination already exists.")
    excluded={Path(x).resolve() for x in exclude if x}
    output.parent.mkdir(parents=True,exist_ok=True)
    with offline_lock(directory):
        salt=os.urandom(16);nonce=os.urandom(12);header=MAGIC+salt+nonce
        key=derive(password,salt);encryptor=Cipher(algorithms.AES(key),modes.GCM(nonce)).encryptor()
        encryptor.authenticate_additional_data(header)
        fd,temp=tempfile.mkstemp(dir=output.parent,prefix=".rag-backup-")
        try:
            with os.fdopen(fd,"wb") as out:
                out.write(header);writer=EncryptedWriter(out,encryptor)
                hashes={}
                with zipfile.ZipFile(writer,"w",compression=zipfile.ZIP_DEFLATED,allowZip64=True) as z:
                    for path in sorted(directory.rglob("*")):
                        if path.is_symlink():raise ValueError("Database contains a symbolic link; backup aborted.")
                        if not path.is_file() or path.name in {LOCK_NAME,".env","manifest.json"} or path.resolve() in excluded:continue
                        relative=path.relative_to(directory).as_posix()
                        h=hashlib.sha256()
                        with path.open("rb") as src,z.open(relative,"w",force_zip64=True) as dest:
                            while chunk:=src.read(1024*1024):h.update(chunk);dest.write(chunk)
                        hashes[relative]=h.hexdigest()
                    z.writestr("manifest.json",json.dumps({"version":1,"files":hashes}))
                out.write(encryptor.finalize());out.write(encryptor.tag);out.flush();os.fsync(out.fileno())
            # Atomic publication without replacing existing files.
            if os.name=="nt":os.rename(temp,output)  # Windows rename fails if destination exists.
            else:os.link(temp,output)
            return len(hashes)
        finally:
            if os.path.exists(temp):os.unlink(temp)

def restore_db(archive,destination,password):
    archive=Path(archive).resolve(strict=True);destination=Path(destination).resolve()
    if destination.exists():raise FileExistsError("Restore destination must be a new directory.")
    destination.parent.mkdir(parents=True,exist_ok=True)
    with archive.open("rb") as src,tempfile.TemporaryFile() as plaintext:
        header=src.read(len(MAGIC)+28)
        if not header.startswith(MAGIC) or len(header)!=len(MAGIC)+28:raise ValueError("Invalid backup header")
        salt=header[len(MAGIC):len(MAGIC)+16];nonce=header[-12:]
        src.seek(0,2);remaining=src.tell()-len(header)-16
        if remaining<=0:raise ValueError("Truncated backup")
        src.seek(-16,2);tag=src.read(16);src.seek(len(header))
        decryptor=Cipher(algorithms.AES(derive(password,salt)),modes.GCM(nonce,tag)).decryptor()
        decryptor.authenticate_additional_data(header)
        while remaining:
            chunk=src.read(min(1024*1024,remaining))
            if not chunk:raise ValueError("Truncated backup")
            remaining-=len(chunk);plaintext.write(decryptor.update(chunk))
        plaintext.write(decryptor.finalize());plaintext.seek(0)
        with zipfile.ZipFile(plaintext) as z,tempfile.TemporaryDirectory(dir=destination.parent,prefix=".rag-restore-") as staging:
            info=z.infolist()
            if len(info)>100001 or sum(i.file_size for i in info)>30*1024**3:raise ValueError("Backup exceeds restore limits")
            if len({i.filename for i in info})!=len(info):raise ValueError("Duplicate archive names")
            manifest=json.loads(z.read("manifest.json"))
            if manifest.get("version")!=1 or set(manifest["files"])!={i.filename for i in info if i.filename!="manifest.json"}:raise ValueError("Invalid backup manifest")
            target=Path(staging)/"validated";target.mkdir()
            for name,expected in manifest["files"].items():
                p=PurePosixPath(name)
                if not name or p.is_absolute() or ".." in p.parts or "\\" in name or ":" in name or p.name==LOCK_NAME:raise ValueError("Unsafe backup member")
                out=target.joinpath(*p.parts);out.parent.mkdir(parents=True,exist_ok=True)
                h=hashlib.sha256()
                with z.open(name) as source,out.open("xb") as dest:
                    while chunk:=source.read(1024*1024):h.update(chunk);dest.write(chunk)
                if h.hexdigest()!=expected:raise ValueError("Backup integrity check failed")
            if destination.exists():raise FileExistsError("Restore destination already exists")
            target.rename(destination)
            return len(manifest["files"])
