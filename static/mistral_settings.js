(() => {
    const catalog = JSON.parse(document.getElementById('mistral-catalog').textContent);
    const select = document.getElementById('mistral-preset');
    const model = document.querySelector('[name=mistral_model]');
    const info = document.getElementById('mistral-model-info');
    function update(apply) {
        const preset = catalog.models.find(row => row.id === model.value.trim());
        if (!preset) {
            select.value = '';
            info.textContent = 'Modèle personnalisé : quotas et tarif à vérifier dans votre console Mistral.';
            return;
        }
        select.value = preset.id;
        if (apply) {
            for (const metric of ['rps', 'tpm']) {
                if (preset[metric] != null) document.querySelector('[name=mistral_' + metric + ']').value = preset[metric];
            }
            if (preset.rps != null) document.querySelector('[name=mistral_rpm]').value = Math.floor(preset.rps * 60);
        }
        let text = preset.origin + '. RPS : ' + (preset.rps ?? 'non communiqué') +
            ' ; TPM : ' + (preset.tpm ?? 'non communiqué') + '. ';
        if (preset.input_price != null && preset.output_price != null) {
            const price = (1000 * preset.input_price + 50 * preset.output_price) / 1000;
            text += 'Estimation pour 1 000 emails : ' + price.toFixed(3) +
                ' USD, sur une hypothèse de 1 000 tokens en entrée et 50 en sortie par email. ' +
                'Tarif standard au ' + catalog.updated +
                ', hors taxes, change, majoration régionale, retries et cache. Ce n’est ni un devis ni le solde de votre compte.';
        } else {
            text += 'Prix non confirmé pour cet alias : estimation indisponible.';
        }
        text += ' Les limites du PDF sont aussi appliquées côté serveur ; des réglages locaux plus faibles restent prioritaires.';
        info.textContent = text;
    }
    select.addEventListener('change', () => {
        if (select.value) model.value = select.value;
        update(true);
    });
    model.addEventListener('input', () => update(false));
    update(false);
})();
