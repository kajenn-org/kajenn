// Copyright 2025 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
/**
 * The browser logic of the administration page (index.py).
 *
 * A save sends the form values to the endpoint of its tab. During the call the Save control of the tab is
 * disabled, so one click gives one write. A refused save keeps the form and shows the error. A saved record
 * reloads the list, the shared choices and the record itself. A save that removed the caller (signed_out)
 * loads the page again, so the login dialog opens. A new API key is shown once, in the tab Data
 * only, and is removed when another record is selected.
 */
import {Bag} from '@gramlot/gramlot/page';

const TABS = {user: 'users', group: 'groups', tag: 'tags', token: 'tokens'};

const NEW_RECORDS = {
    user: () => ({title: 'New user', loaded: true, locked: false, identity: '', email: '', status: 'confirmed',
                  groups: '', primary_group: '', tags: '', effective: '', password: '', password_confirm: ''}),
    group: () => ({title: 'New group', loaded: true, locked: false, code: '', description: '', tags: '', members: ''}),
    tag: () => ({title: 'New tag', loaded: true, locked: false, code: '', description: '', parent: '',
                 used_by: '—', deletable: false}),
    token: () => ({title: 'Issue an API token', loaded: true, locked: false, user: '', all_tags: false, tags: '',
                   expires: '', state: '', revocable: false}),
};

export class Logic {
    newRecord(node, {kind}) {
        const tab = TABS[kind];
        node.SET(`${tab}.record`, new Bag(NEW_RECORDS[kind]()));
        node.SET(`${tab}.issued`, null);
        node.SET(`${tab}.error`, null);
        node.SET(`${tab}.notice`, null);
        node.SET(`${tab}.editing`, true);
    }

    openRecord(node, event) {
        // A double click on a row: the click before it selected the row and loads its record.
        // The rows can be inside the shadow root of the grid: read the composed path.
        const onRow = event.composedPath().some(element => element.matches?.('tr[data-row]'));
        if (!onRow || !node.GET('.selected')) return;
        node.SET('.error', null);
        node.SET('.notice', null);
        node.SET('.editing', true);
    }

    clearIssued(node) {
        node.SET('tokens.issued', null);
    }

    async write(node, kind, method, params, notice) {
        const tab = TABS[kind];
        if (node.GET(`${tab}.busy`)) return null;
        node.SET(`${tab}.busy`, true);
        node.SET(`${tab}.error`, null);
        node.SET(`${tab}.notice`, null);
        let answer;
        try {
            answer = await this.page.rpc.call('data', method, params);
        } catch (error) {
            node.SET(`${tab}.error`, `${error.message}. Read the list again before you repeat the change.`);
            node.SET(`${tab}.busy`, false);
            return null;
        }
        node.SET(`${tab}.busy`, false);
        if (!answer.getItem('ok')) {
            node.SET(`${tab}.error`, answer.getItem('error'));
            return null;
        }
        if (answer.getItem('signed_out')) {
            window.location.reload();
            return null;
        }
        node.SET(`${tab}.notice`, notice);
        node.FIRE(`${tab}.reload`);
        node.FIRE('auth.reloadChoices');
        return answer;
    }

    async reloadRecord(node, kind, key) {
        const tab = TABS[kind];
        if (node.GET(`${tab}.selected`) === key) {
            node.SET(`${tab}.record`, await this.page.rpc.call('data', `${kind}_record`, {key}));
        } else {
            node.SET(`${tab}.selected`, key);
        }
    }

    async closeAfterSave(node, kind, key) {
        // A save that succeeds closes the dialog; the list keeps the saved record selected.
        await this.reloadRecord(node, kind, key);
        node.SET(`${TABS[kind]}.editing`, false);
    }

    async saveUser(node, {record}) {
        const answer = await this.write(node, 'user', 'user_save', {record}, 'User saved.');
        if (answer) await this.closeAfterSave(node, 'user', record.getItem('identity').trim());
    }

    async setPassword(node, {record}) {
        const identity = record.getItem('identity');
        const answer = await this.write(node, 'user', 'user_password', {
            identity, password: record.getItem('password'), password_confirm: record.getItem('password_confirm'),
        }, 'Password set. The sessions of the user stay open until they sign out or expire.');
        node.SET('users.record.password', '');
        node.SET('users.record.password_confirm', '');
        if (answer) await this.reloadRecord(node, 'user', identity);
    }

    async saveGroup(node, {record}) {
        const answer = await this.write(node, 'group', 'group_save', {record}, 'Group saved.');
        if (answer) {
            node.FIRE('users.reload');
            await this.closeAfterSave(node, 'group', record.getItem('code').trim());
        }
    }

    async saveTag(node, {record}) {
        const answer = await this.write(node, 'tag', 'tag_save', {record}, 'Tag saved.');
        if (answer) await this.closeAfterSave(node, 'tag', record.getItem('code').trim());
    }

    async issueToken(node, {record}) {
        const answer = await this.write(node, 'token', 'token_issue', {record}, 'Token issued.');
        if (!answer) return;
        node.SET('tokens.record', new Bag({loaded: false}));
        node.SET('tokens.issued', answer.getItem('key'));
    }

    afterDelete(node, {kind, result}) {
        if (!result) return;
        const tab = TABS[kind];
        if (!result.getItem('ok')) {
            node.SET(`${tab}.error`, result.getItem('error'));
            return;
        }
        node.SET(`${tab}.error`, null);
        node.SET(`${tab}.notice`, 'Done.');
        node.SET(`${tab}.record`, new Bag({loaded: false}));
        node.SET(`${tab}.editing`, false);
        node.FIRE(`${tab}.reload`);
        node.FIRE('auth.reloadChoices');
        if (kind === 'token') node.SET(`${tab}.issued`, null);
    }

    async signOut(node) {
        await this.page.rpc.call('data', 'sign_out', {});
        window.location.reload();
    }
}
