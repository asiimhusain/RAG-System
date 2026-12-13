(() => {
    if (window.matchMedia('(hover: none) and (pointer: coarse)').matches) return;
    if (document.getElementById('smooth-cursor')) return;

    const POINTER_STORAGE_KEY = 'rag-smooth-cursor-position-v1';
    let restoredPointer = null;
    try {
        const saved = JSON.parse(sessionStorage.getItem(POINTER_STORAGE_KEY) || 'null');
        if (saved && Number.isFinite(saved.x) && Number.isFinite(saved.y)) {
            restoredPointer = {
                x: Math.max(0, Math.min(window.innerWidth, saved.x)),
                y: Math.max(0, Math.min(window.innerHeight, saved.y))
            };
        }
    } catch (error) {
        // Keep the native cursor available if session storage is blocked.
    }

    const cursor = document.createElement('div');
    cursor.id = 'smooth-cursor';
    cursor.className = 'smooth-cursor';
    cursor.setAttribute('aria-hidden', 'true');
    cursor.style.visibility = restoredPointer ? 'visible' : 'hidden';
    const supportsTopLayer = typeof cursor.showPopover === 'function' && typeof cursor.hidePopover === 'function';
    if (supportsTopLayer) cursor.setAttribute('popover', 'manual');
    cursor.innerHTML = `
        <svg xmlns="http://www.w3.org/2000/svg" width="22" height="24" viewBox="0 0 50 54" fill="none" focusable="false">
            <g filter="url(#filter0_d_91_7928)">
                <path d="M42.6817 41.1495L27.5103 6.79925C26.7269 5.02557 24.2082 5.02558 23.3927 6.79925L7.59814 41.1495C6.75833 42.9759 8.52712 44.8902 10.4125 44.1954L24.3757 39.0496C24.8829 38.8627 25.4385 38.8627 25.9422 39.0496L39.8121 44.1954C41.6849 44.8902 43.4884 42.9759 42.6817 41.1495Z" fill="currentColor"></path>
                <path d="M43.7146 40.6933L28.5431 6.34306C27.3556 3.65428 23.5772 3.69516 22.3668 6.32755L6.57226 40.6778C5.3134 43.4156 7.97238 46.298 10.803 45.2549L24.7662 40.109C25.0221 40.0147 25.2999 40.0156 25.5494 40.1082L39.4193 45.254C42.2261 46.2953 44.9254 43.4347 43.7146 40.6933Z" stroke="none"></path>
            </g>
            <defs>
                <filter id="filter0_d_91_7928" x="0.602397" y="0.952444" width="49.0584" height="52.428" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB">
                    <feFlood flood-opacity="0" result="BackgroundImageFix"></feFlood>
                    <feColorMatrix in="SourceAlpha" type="matrix" values="0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 127 0" result="hardAlpha"></feColorMatrix>
                    <feOffset dy="2.25825"></feOffset>
                    <feGaussianBlur stdDeviation="2.25825"></feGaussianBlur>
                    <feComposite in2="hardAlpha" operator="out"></feComposite>
                    <feColorMatrix type="matrix" values="0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0.08 0"></feColorMatrix>
                    <feBlend mode="normal" in2="BackgroundImageFix" result="effect1_dropShadow_91_7928"></feBlend>
                    <feBlend mode="normal" in="SourceGraphic" in2="effect1_dropShadow_91_7928" result="shape"></feBlend>
                </filter>
            </defs>
        </svg>`;
    document.documentElement.appendChild(cursor);
    if (restoredPointer) document.documentElement.classList.add('smooth-cursor-active');

    let isTopLayerCursor = false;
    if (supportsTopLayer) {
        try {
            cursor.showPopover();
            isTopLayerCursor = true;
        } catch (error) {
            cursor.removeAttribute('popover');
        }
    }

    let fallbackDialog = null;
    let hasPointerPosition = Boolean(restoredPointer);
    let lastClientX = restoredPointer?.x ?? window.innerWidth / 2;
    let lastClientY = restoredPointer?.y ?? window.innerHeight / 2;

    function getHostPoint(clientX, clientY, dialog) {
        if (!dialog) return { x: clientX, y: clientY };
        const rect = dialog.getBoundingClientRect();
        const scaleX = dialog.offsetWidth ? rect.width / dialog.offsetWidth : 1;
        const scaleY = dialog.offsetHeight ? rect.height / dialog.offsetHeight : 1;
        return {
            x: (clientX - rect.left) / (scaleX || 1),
            y: (clientY - rect.top) / (scaleY || 1)
        };
    }

    function syncCursorLayer(records = []) {
        const openedDialog = records.find(({ target }) => target instanceof HTMLDialogElement && target.open)?.target;

        if (isTopLayerCursor) {
            if (openedDialog && cursor.matches(':popover-open')) {
                cursor.hidePopover();
                cursor.showPopover();
            }
            return;
        }

        const dialogs = [...document.querySelectorAll('dialog[open]')].filter((dialog) => dialog.open);
        const nextDialog = dialogs[dialogs.length - 1] || null;
        if (nextDialog === fallbackDialog) return;

        fallbackDialog = nextDialog;
        const point = getHostPoint(lastClientX, lastClientY, fallbackDialog);
        x = point.x;
        y = point.y;
        targetX = point.x;
        targetY = point.y;
        (fallbackDialog || document.body).appendChild(cursor);
        cursor.style.transform = `translate(${x}px, ${y}px) translate(-50%, -50%) rotate(${rotation}deg) scale(${scale})`;
    }

    const dialogObserver = new MutationObserver(syncCursorLayer);
    dialogObserver.observe(document.documentElement, {
        subtree: true,
        attributes: true,
        attributeFilter: ['open']
    });

    const initialPoint = getHostPoint(lastClientX, lastClientY, fallbackDialog);
    let targetX = initialPoint.x;
    let targetY = initialPoint.y;
    let x = targetX;
    let y = targetY;
    let scale = 1;
    let targetScale = 1;
    let lastMouseX = targetX;
    let lastMouseY = targetY;
    let lastTime = performance.now();
    let rotation = 0;
    let smoothedVelocityX = 0;
    let smoothedVelocityY = 0;
    let isUpdating = false;
    let frameId = null;

    const POSITION_LERP = 0.22;
    const ROTATION_LERP = 0.16;
    const SCALE_LERP = 0.22;
    const VELOCITY_LERP = 0.22;
    const SPEED_THRESHOLD = 0.10;

    cursor.style.transform = `translate(${x}px, ${y}px) translate(-50%, -50%) rotate(${rotation}deg) scale(${scale})`;
    syncCursorLayer();

    function lerpAngle(from, to, amount) {
        const difference = ((to - from + 540) % 360) - 180;
        return from + difference * amount;
    }

    function update(now) {
        if (document.hidden) {
            isUpdating = false;
            frameId = null;
            cursor.style.willChange = 'auto';
            return;
        }

        const deltaTime = Math.max(1, now - lastTime);
        const dx = targetX - x;
        const dy = targetY - y;
        x += dx * POSITION_LERP;
        y += dy * POSITION_LERP;

        const velocityX = (targetX - lastMouseX) / deltaTime;
        const velocityY = (targetY - lastMouseY) / deltaTime;
        smoothedVelocityX += (velocityX - smoothedVelocityX) * VELOCITY_LERP;
        smoothedVelocityY += (velocityY - smoothedVelocityY) * VELOCITY_LERP;
        const speed = Math.hypot(smoothedVelocityX, smoothedVelocityY);

        if (speed > 0.001) {
            const targetRotation = Math.atan2(smoothedVelocityY, smoothedVelocityX) * 180 / Math.PI + 90;
            rotation = lerpAngle(rotation, targetRotation, ROTATION_LERP);
        }

        targetScale = speed > SPEED_THRESHOLD ? 0.95 : 1;
        scale += (targetScale - scale) * SCALE_LERP;
        cursor.style.transform = `translate(${x}px, ${y}px) translate(-50%, -50%) rotate(${rotation}deg) scale(${scale})`;

        lastTime = now;
        lastMouseX = targetX;
        lastMouseY = targetY;

        if (Math.abs(dx) < 0.05 && Math.abs(dy) < 0.05 && Math.abs(scale - targetScale) < 0.005 && speed < 0.001) {
            x = targetX;
            y = targetY;
            scale = targetScale;
            cursor.style.transform = `translate(${x}px, ${y}px) translate(-50%, -50%) rotate(${rotation}deg) scale(${scale})`;
            isUpdating = false;
            frameId = null;
            cursor.style.willChange = 'auto';
            return;
        }

        frameId = requestAnimationFrame(update);
    }

    function wakeUp() {
        if (isUpdating || document.hidden) return;
        isUpdating = true;
        cursor.style.willChange = 'transform';
        lastTime = performance.now();
        if (frameId !== null) cancelAnimationFrame(frameId);
        frameId = requestAnimationFrame(update);
    }

    function updatePointerPosition(clientX, clientY) {
        lastClientX = clientX;
        lastClientY = clientY;
        const point = getHostPoint(lastClientX, lastClientY, fallbackDialog);
        targetX = point.x;
        targetY = point.y;
        if (!hasPointerPosition) {
            hasPointerPosition = true;
            x = targetX;
            y = targetY;
            lastMouseX = targetX;
            lastMouseY = targetY;
            cursor.style.visibility = 'visible';
            document.documentElement.classList.add('smooth-cursor-active');
            cursor.style.transform = `translate(${x}px, ${y}px) translate(-50%, -50%) rotate(${rotation}deg) scale(${scale})`;
        }
        wakeUp();
    }

    function onMouseMove(event) {
        updatePointerPosition(event.clientX, event.clientY);
    }

    function savePointerPosition(event) {
        if (event && event.pointerType && event.pointerType !== 'mouse') return;
        if (event && Number.isFinite(event.clientX) && Number.isFinite(event.clientY)) {
            updatePointerPosition(event.clientX, event.clientY);
        }
        if (!hasPointerPosition) return;
        try {
            sessionStorage.setItem(POINTER_STORAGE_KEY, JSON.stringify({ x: lastClientX, y: lastClientY }));
        } catch (error) {
            // Navigation still works if session storage is blocked.
        }
    }

    window.addEventListener('mousemove', onMouseMove, {passive: true});
    window.addEventListener('pointerdown', savePointerPosition, {capture: true, passive: true});
    window.addEventListener('pagehide', savePointerPosition);
})();
