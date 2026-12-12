const featuresDialog = document.getElementById('features-dialog');
const featuresTab = document.getElementById('features-tab');
const closeFeaturesButton = document.getElementById('close-features');
const learnMoreButton = document.getElementById('features-learn-more');
const moreFeatures = document.getElementById('more-features');
const featureCards = featuresDialog ? [...featuresDialog.querySelectorAll('.resource-card')] : [];

if (featuresDialog && featuresTab && closeFeaturesButton && learnMoreButton && moreFeatures) {
    let closeTimer = 0;

    function setFeaturesExpanded(expanded) {
        moreFeatures.hidden = !expanded;
        learnMoreButton.setAttribute('aria-expanded', String(expanded));
        learnMoreButton.querySelector('span').textContent = expanded ? 'Show fewer features' : 'Learn more';
    }

    function openFeatures() {
        if (featuresDialog.open) return;
        window.clearTimeout(closeTimer);
        setFeaturesExpanded(false);
        featureCards.forEach((card, index) => card.style.setProperty('--card-index', index));
        featuresDialog.classList.remove('is-open');
        featuresDialog.showModal();
        window.requestAnimationFrame(() => window.requestAnimationFrame(() => {
            featuresDialog.classList.add('is-open');
        }));
    }

    function closeFeatures() {
        if (!featuresDialog.open) return;
        featuresDialog.classList.remove('is-open');
        window.clearTimeout(closeTimer);
        closeTimer = window.setTimeout(() => {
            if (featuresDialog.open) featuresDialog.close();
        }, 300);
    }

    featuresTab.addEventListener('click', openFeatures);
    closeFeaturesButton.addEventListener('click', closeFeatures);
    learnMoreButton.addEventListener('click', () => {
        const expanded = learnMoreButton.getAttribute('aria-expanded') !== 'true';
        setFeaturesExpanded(expanded);
    });
    featuresDialog.addEventListener('close', () => setFeaturesExpanded(false));
    featuresDialog.addEventListener('cancel', (event) => {
        event.preventDefault();
        closeFeatures();
    });
    featuresDialog.addEventListener('click', (event) => {
        if (event.target === featuresDialog) closeFeatures();
    });
}
