// Copyright 2025 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
/**
 * The browser logic of the login dialog (login.py).
 *
 * Step 1 sends the username and the password; the answer gives a challenge and the groups of the user. The
 * password is removed from the page Data at once. Zero or one group confirm at once; several groups show the
 * group choice. Step 2 confirms with the challenge. The challenge lives on this logic group only: never in Data,
 * the URL or storage.
 *
 * Every step 1 has an attempt number. An answer of an older attempt, or one that arrives after Cancel, is
 * ignored, and its challenge is cancelled on the server. During step 2 Sign in and Cancel are disabled. A lost
 * answer reads the session state before the dialog offers a new sign-in.
 *
 * Embedded (`?embedded=1`, inside the frame of a protected page) the result goes to the parent window as
 * `{type: "kajenn-login", status}`, to its own origin only. Standalone, a sign-in opens `next` when it is a local
 * path, else the administration page.
 */
const ORIGIN = window.location.origin;

function localNext(value) {
    if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//') || value.includes('\\')) {
        return null;
    }
    const target = new URL(value, ORIGIN);
    return target.origin === ORIGIN ? target.pathname + target.search + target.hash : null;
}

export class Logic {
    async start(node) {
        const query = new URLSearchParams(window.location.search);
        this.embedded = query.get('embedded') === '1';
        this.next = localNext(query.get('next')) ?? './';
        this.attempt = 0;
        this.challenge = null;
        this.reset(node);
        if (!this.embedded) {
            await this.readSession(node);
            return;
        }
        window.addEventListener('message', event => {
            if (event.origin !== ORIGIN || event.source !== window.parent) return;
            if (event.data?.type === 'kajenn-login' && event.data.action === 'cancel') this.cancel(node);
        });
        window.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || event.defaultPrevented) return;
            event.preventDefault();
            this.cancel(node);
        });
        window.parent.postMessage({type: 'kajenn-login', status: 'ready'}, ORIGIN);
    }

    reset(node, error = null) {
        node.SET('login.password', '');
        node.SET('login.group', '');
        node.SET('login.groupValues', '');
        node.SET('login.choosing', false);
        node.SET('login.busy', false);
        node.SET('login.committing', false);
        node.SET('login.error', error);
    }

    async readSession(node) {
        const state = await this.page.rpc.call('data', 'session_state', {});
        const identity = state.getItem('identity');
        node.SET('login.session.identity', identity);
        node.SET('login.session.group', state.getItem('group') || '—');
        node.SET('login.signedIn', Boolean(identity));
        return Boolean(identity);
    }

    async signIn(node, {identity, password, group}) {
        if (node.GET('login.busy')) return;
        if (node.GET('login.choosing')) {
            await this.confirm(node, group);
            return;
        }
        if (!identity || !password) {
            node.SET('login.error', 'Enter the username and the password.');
            return;
        }
        const attempt = ++this.attempt;
        node.SET('login.busy', true);
        node.SET('login.error', null);
        node.SET('login.password', '');
        let answer;
        try {
            this.checking = this.page.rpc.call('data', 'check_credentials', {identity, password});
            answer = await this.checking;
        } catch (error) {
            if (attempt === this.attempt) await this.lost(node);
            return;
        } finally {
            this.checking = null;
        }
        if (attempt !== this.attempt) return; // cancel() owns the late response.
        const challenge = answer.getItem('challenge');
        if (!challenge) {
            this.reset(node, answer.getItem('error'));
            return;
        }
        this.challenge = challenge;
        const groups = (answer.getItem('groups') || '').split(',').filter(Boolean);
        if (groups.length <= 1) {
            await this.confirm(node, '');
            return;
        }
        node.SET('login.groupValues', answer.getItem('groupValues'));
        node.SET('login.group', '');
        node.SET('login.choosing', true);
        node.SET('login.busy', false);
    }

    async confirm(node, group) {
        if (node.GET('login.choosing') && !group) {
            node.SET('login.error', 'Select the active group.');
            return;
        }
        const attempt = this.attempt;
        node.SET('login.busy', true);
        node.SET('login.committing', true);
        let answer;
        try {
            answer = await this.page.rpc.call('data', 'confirm_group', {challenge: this.challenge, group: group || ''});
        } catch (error) {
            await this.lost(node);
            return;
        }
        if (attempt !== this.attempt) return;
        const error = answer.getItem('error');
        if (error && answer.getItem('retry')) {
            node.SET('login.error', error);
            node.SET('login.busy', false);
            node.SET('login.committing', false);
            return;
        }
        this.challenge = null;
        if (error) {
            this.reset(node, error);
            return;
        }
        this.finish(node, 'signed-in');
    }

    async cancel(node) {
        if (this.cancelling || node.GET('login.committing')) return;
        this.cancelling = true;
        this.attempt += 1;
        node.SET('login.busy', true);
        try {
            // Keep the frame alive until even a late challenge has been discarded.
            if (this.checking) {
                const answer = await this.checking.catch(() => null);
                this.challenge = answer?.getItem('challenge');
            }
            if (this.challenge) await this.page.rpc.call('data', 'cancel_attempt', {challenge: this.challenge});
        } catch (error) {
            node.SET('login.error', 'Could not cancel sign-in. Try Cancel again.');
            return;
        } finally {
            this.cancelling = false;
        }
        this.challenge = null;
        this.reset(node);
        node.SET('login.identity', '');
        this.finish(node, 'cancelled');
    }

    async lost(node) {
        // The answer is lost: the session may be signed in. Read it before offering a new sign-in.
        this.challenge = null;
        let signedIn = false;
        try {
            signedIn = await this.readSession(node);
        } catch (error) {
            this.reset(node, 'The server did not answer. Try again.');
            return;
        }
        if (signedIn) {
            this.finish(node, 'signed-in');
        } else {
            this.reset(node, 'The server did not answer. Try again.');
        }
    }

    finish(node, status) {
        if (this.embedded) {
            window.parent.postMessage({type: 'kajenn-login', status}, ORIGIN);
            return;
        }
        if (status === 'signed-in') {
            window.location.assign(this.next);
        } else {
            node.SET('login.error', 'Sign-in cancelled.');
        }
    }

    openProvider(node, {url}) {
        // The provider page refuses to load in a frame: open it in the top window, back to the page after login.
        const target = new URL(url, ORIGIN);
        const back = new URL(this.next, window.location.href);
        target.searchParams.set('next', back.pathname + back.search);
        window.top.location.assign(target.href);
    }

    async signOut(node) {
        await this.page.rpc.call('data', 'sign_out', {});
        window.location.reload();
    }
}
