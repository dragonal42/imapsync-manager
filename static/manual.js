const manualAlert = Swal.mixin({
    customClass: {popup: 'manual-dialog'},
    showCloseButton: true,
    closeButtonAriaLabel: 'Fermer',
    didOpen: popup => {
        const toolbar = document.createElement('div');
        toolbar.className = 'manual-dialog-toolbar';
        toolbar.append(Swal.getActions(), Swal.getCloseButton());
        popup.prepend(toolbar);
    }
});
function revealManualField(field) {
    document.getElementById('manual-workspace').dispatchEvent(new CustomEvent('tabs:reveal', {detail: field}));
}
async function validateManualFields(names) {
    for (const name of names) {
        const field = manualForm.elements[name];
        if (!field || field.disabled) continue;
        if (!field.value.trim() || !field.checkValidity()) {
            revealManualField(field);
            await manualAlert.fire({title: 'Champ à vérifier', text: 'Complétez les champs requis et vérifiez les valeurs saisies.', icon: 'error', confirmButtonText: 'Revenir au champ'});
            field.focus();
            return false;
        }
    }
    return true;
}
const manualForm = document.getElementById('manual-form');
const runButton = document.getElementById('bt-sync');
const aiButton = document.getElementById('bt-ai');
const contactsButton = document.getElementById('bt-contacts');
const sendersButton = document.getElementById('bt-senders');
const copySendersButton = document.getElementById('bt-copy-senders');
const stopButton = document.getElementById('bt-abort');
let runId = sessionStorage.getItem('imapsync-manual-run');
let polling = false;
async function pollManual() {
    if (!runId || polling) return;
    polling = true;
    try {
        const response = await fetch('/api/logs/' + encodeURIComponent(runId));
        if (!response.ok || response.redirected) throw new Error('Ce journal est inaccessible. Vérifiez votre connexion.');
        const result = await response.json();
        if (result.contact_export && result.finished && result.status === 'Succès') {
            showContacts(result.contacts, runId);
        }
        document.getElementById('output').textContent = result.log;
        document.getElementById('manual-status').textContent = result.sender_export && result.finished && result.status === 'Succès' ? `Extraction terminée : dossier ${result.resolved_sent_folder || "Envoyés"} : ${result.scanned_messages} messages examinés${result.sent_total_messages != null ? ` sur ${result.sent_total_messages} présents` : ""} ; ${result.sender_count} adresses uniques après déduplication et filtre liste blanche. Copiez la liste ci-dessous.` : result.status;
        copySendersButton.hidden = result.contact_export || !(result.sender_export && result.finished && result.status === 'Succès' && result.sender_count > 0);
        if (result.contact_export && result.finished && result.status === 'Succès') {
            document.getElementById('manual-status').textContent = 'Extraction terminée : ' + result.sender_count + ' contacts. Vérifiez le tableau avant export.';
        }
        const link = document.getElementById('manual-log');
        link.href = '/logs/' + encodeURIComponent(runId); link.hidden = result.retained === false;
        runButton.disabled = aiButton.disabled = sendersButton.disabled = contactsButton.disabled = !result.finished; stopButton.disabled = result.finished;
        if (result.finished) {
            sessionStorage.removeItem('imapsync-manual-run'); runId = null;
            if (result.status === 'Erreur' || result.status === 'Succès avec avertissement') {
                await manualAlert.fire({title: result.status === 'Erreur' ? 'Échec du traitement' : 'Traitement avec avertissement',
                    text: (result.log || 'Consultez le journal pour les détails.').slice(-6000),
                    icon: result.status === 'Erreur' ? 'error' : 'warning', confirmButtonText: 'Fermer'});
            } else {
                showToast('Exécution : ' + result.status, result.status === 'Succès' ? 'success' : 'info');
            }
        } else setTimeout(pollManual, 1500);
    } catch (error) {
        runButton.disabled = aiButton.disabled = sendersButton.disabled = contactsButton.disabled = false; stopButton.disabled = true;
        await manualAlert.fire({title: 'Suivi interrompu', text: error.message, icon: 'error'});
    } finally { polling = false; }
}
async function startManual(aiOnly, sendersOnly = false, contactsOnly = false) {
    if (runButton.disabled) return;
    const fields = aiOnly ? (sendersOnly ? ['host1', 'user1', 'sent_folder', 'sent_limit'] : ['host1', 'user1', 'source_folder', 'nPeriodeJours']) : ['host1', 'user1', 'host2', 'user2', 'transfer_days'];
    if (!await validateManualFields(fields)) return;
    runButton.disabled = aiButton.disabled = sendersButton.disabled = contactsButton.disabled = true;
    try {
        if (!sendersOnly && (aiOnly ? manualForm.elements.ai_mode.value === 'move' : manualForm.elements.delete1.checked || manualForm.elements.delete2.checked)) {
            const result = await manualAlert.fire({title: aiOnly ? 'Confirmer le tri IA' : 'Confirmer les suppressions de messages', text: aiOnly ? 'Les messages détectés seront déplacés vers les quarantaines de la source. Aucun transfert vers la destination.' : 'Les options choisies peuvent supprimer définitivement des emails. Vérifiez les boîtes source et destination.', icon: 'warning', showCancelButton: true, confirmButtonText: 'Lancer avec ces options', cancelButtonText: 'Annuler', focusCancel: true});
            if (!result.isConfirmed) { runButton.disabled = aiButton.disabled = sendersButton.disabled = contactsButton.disabled = false; return; }
        }
        const body = new FormData(manualForm);
        if (aiOnly) {
            body.set('action', contactsOnly ? 'contacts' : sendersOnly ? 'senders' : 'ai');
            for (const name of ['host2', 'user2', 'password2', 'oauth2_token2', 'delete1', 'delete2', 'dry', 'justlogin', 'justfolders', 'justfoldersizes']) body.delete(name);
        }
        copySendersButton.hidden = true;
        document.getElementById('contact-results').hidden = true;
        document.getElementById('output').textContent = '';
        document.getElementById('manual-status').textContent = 'Lancement en cours…';
        const response = await apiPost(manualForm.action, body);
        const result = await response.json();
        runId = result.run_id; sessionStorage.setItem('imapsync-manual-run', runId);
        stopButton.disabled = false;
        showToast(result.message);
        setTimeout(pollManual, 250);
    } catch (error) { runButton.disabled = aiButton.disabled = sendersButton.disabled = contactsButton.disabled = false; document.getElementById('manual-status').textContent = 'Lancement impossible'; await manualAlert.fire({title: 'Lancement impossible', text: error.message, icon: 'error'}); }
}
manualForm.addEventListener('submit', event => {
    event.preventDefault();
    if (document.activeElement?.closest('#contact-table')) return;
    startManual(false);
});
aiButton.addEventListener('click', () => startManual(true));
sendersButton.addEventListener('click', () => startManual(true, true));
contactsButton.addEventListener('click', () => startManual(true, true, true));
copySendersButton.addEventListener('click', async () => {
    try {
        await navigator.clipboard.writeText(document.getElementById('output').textContent);
        showToast('Adresses copiées');
    } catch (_) {
        const selection = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(document.getElementById('output'));
        selection.removeAllRanges(); selection.addRange(range);
        showToast('Liste sélectionnée : utilisez Copier ou Ctrl+C', 'info');
    }
});
stopButton.addEventListener('click', async () => {
    if (!runId) return;
    stopButton.disabled = true;
    try {
        const body = new FormData(); body.set('abort', 'on'); body.set('run_id', runId);
        await apiPost('/cgi-bin/imapsync', body); showToast('Arrêt demandé', 'info');
    } catch (error) { stopButton.disabled = false; await manualAlert.fire({title: 'Arrêt impossible', text: error.message, icon: 'error'}); }
});
let contactsRunId = null;
let contactTable = null;
const contactFields = ['email', 'display_name', 'first_name', 'last_name', 'company', 'phone'];
function cleanContactName(value) {
    let name = String(value || '').trim();
    const pairs = {"'": "'", '"': '"', '«': '»', '“': '”', '‘': '’'};
    while (name.length >= 2 && pairs[name[0]] === name.at(-1)) name = name.slice(1, -1).trim();
    return name;
}
function contactCount() {
    if (!contactTable) return;
    document.getElementById('contact-count').textContent = contactTable.getSelectedData().length + ' sélectionnés sur ' + contactTable.getDataCount() + ' contacts.';
}
function showContacts(contacts, id) {
    contactsRunId = id;
    document.getElementById('contact-results').hidden = false;
    if (contactTable) contactTable.destroy();
    const data = contacts.map((contact, index) => ({...contact, _id: index + 1,
        display_name: cleanContactName(contact.display_name), first_name: cleanContactName(contact.first_name), last_name: cleanContactName(contact.last_name)}));
    contactTable = new Tabulator('#contact-table', {
        data, index: '_id', height: '440px', rowHeight: 34, layout: 'fitDataStretch', editTriggerEvent: 'click',
        selectableRows: 'highlight', selectableRowsPersistence: true,
        placeholder: 'Aucun contact à afficher',
        columnDefaults: {formatter: 'plaintext', headerFilter: 'input', minWidth: 140},
        columns: [
            {title: 'Exporter', formatter: 'rowSelection', titleFormatter: 'rowSelection', headerSort: false, headerFilter: false,
                width: 85, minWidth: 85, hozAlign: 'center', cellClick: (event, cell) => cell.getRow().toggleSelect()},
            ...[
                ['email', 'Email'], ['display_name', 'Nom affiché'], ['first_name', 'Prénom'],
                ['last_name', 'Nom'], ['company', 'Société'], ['phone', 'Téléphone']
            ].map(([field, title]) => ({field, title, editor: 'input', editorParams: {elementAttributes: {maxlength: field === 'email' ? '254' : '200'}},
                ...(field.includes('name') ? {mutator: cleanContactName} : {})})),
            {field: 'source', title: 'Information trouvée dans', editor: false}
        ]
    });
    contactTable.on('tableBuilt', () => {contactTable.selectRow(); contactCount();});
    contactTable.on('rowSelectionChanged', contactCount);
}
document.getElementById('manual-workspace').addEventListener('tabs:changed', () => {
    if (contactTable && !document.getElementById('manual-senders').hidden) requestAnimationFrame(() => contactTable.redraw(true));
});
document.getElementById('bt-select-contacts').addEventListener('click', () => contactTable?.selectRow());
document.getElementById('bt-deselect-contacts').addEventListener('click', () => contactTable?.deselectRow());
document.getElementById('contact-table').addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target.matches('input')) event.preventDefault();
});
document.querySelectorAll('[data-contact-export]').forEach(exportButton => exportButton.addEventListener('click', async event => {
    const button = event.currentTarget;
    const format = button.dataset.contactExport;
    const selected = contactTable ? contactTable.getSelectedData() : [];
    if (!selected.length) {
        showToast('Cochez au moins un contact.', 'info');
        return;
    }
    const contacts = selected.map(contact => Object.fromEntries(contactFields.map(field => [field, contact[field] || ''])));
    button.disabled = true;
    try {
        const body = new FormData();
        body.set('contacts', JSON.stringify(contacts));
        const response = await apiPost('/manual/contacts/' + encodeURIComponent(contactsRunId) + '/' + format, body);
        const url = URL.createObjectURL(await response.blob());
        const link = document.createElement('a');
        link.href = url;
        link.download = format === 'csv' ? 'contacts.csv' : 'contacts.vcf';
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
        showToast(format === 'csv' ? 'Fichier Outlook CSV téléchargé' : 'Fichier vCard téléchargé');
    } catch (error) {
        await manualAlert.fire({title: 'Export impossible', text: error.message, icon: 'error'});
    } finally {
        button.disabled = false;
    }
}));
if (runId) { runButton.disabled = aiButton.disabled = sendersButton.disabled = contactsButton.disabled = true; pollManual(); }

const folderButton = document.getElementById('bt-folders');
const folderList = document.getElementById('folder-list');
const folderStatus = document.getElementById('folder-list-status');
const folderActions = document.getElementById('folder-list-actions');
folderButton.addEventListener('click', async () => {
    const body = new FormData();
    const saved = manualForm.elements.saved_source;
    if (saved) {
        body.set('saved_source', saved.value);
    } else {
        const credential = manualForm.elements.authmech1.value === 'XOAUTH2' ? 'oauth2_token1' : 'password1';
        for (const name of ['host1', 'user1', 'authmech1', credential]) {
            body.set(name, manualForm.elements[name].value);
        }
    }
    folderButton.disabled = true;
    folderList.replaceChildren();
    folderActions.hidden = true;
    folderStatus.textContent = 'Lecture des dossiers source…';
    try {
        const {folders} = await (await apiPost('/manual/folders', body)).json();
        for (const folder of folders) {
            const label = document.createElement('label');
            label.className = 'check';
            const input = document.createElement('input');
            input.type = 'checkbox';
            input.value = '=' + folder;
            input.disabled = [...input.value].length > 200;
            if (input.disabled) label.title = 'Ce chemin dépasse la longueur autorisée pour une exclusion.';
            label.append(input, document.createTextNode(folder));
            folderList.append(label);
        }
        folderStatus.textContent = folders.length ? folders.length + ' dossier(s) sélectionnable(s).' : 'Aucun dossier sélectionnable.';
        folderActions.hidden = !folders.length;
    } catch (error) {
        folderStatus.textContent = error.message;
        await manualAlert.fire({title: 'Extraction impossible', text: error.message, icon: 'error', confirmButtonText: 'Fermer'});
    } finally {
        folderButton.disabled = false;
    }
});
function selectedFolderExclusions() {
    const rules = [...folderList.querySelectorAll('input:checked')].map(input => input.value);
    if (!rules.length) showToast('Sélectionnez au moins un dossier.', 'info');
    return rules;
}
document.getElementById('bt-copy-folders').addEventListener('click', async () => {
    const rules = selectedFolderExclusions();
    if (!rules.length) return;
    try {
        await navigator.clipboard.writeText(rules.join('\n'));
        showToast('Exclusions copiées');
    } catch (_) {
        await manualAlert.fire({title: 'Exclusions à copier', input: 'textarea', inputValue: rules.join('\n'),
                         inputAttributes: {readonly: 'readonly'}, confirmButtonText: 'Fermer'});
    }
});
document.getElementById('bt-add-folders').addEventListener('click', () => {
    const rules = selectedFolderExclusions();
    if (!rules.length) return;
    const field = manualForm.elements.folder_exclusions;
    const combined = [...new Set([...field.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean), ...rules])];
    if (combined.length > 40 || combined.join('\n').length > 8000) {
        manualAlert.fire({title: 'Trop d’exclusions', text: 'La liste accepte au plus 40 motifs et 8 000 caractères.', icon: 'error', confirmButtonText: 'Fermer'});
        return;
    }
    field.value = combined.join('\n');
    revealManualField(field);
    field.focus();
    showToast('Exclusions ajoutées au transfert manuel');
});
