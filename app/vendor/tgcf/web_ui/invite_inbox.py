"""Configure and monitor the invite inbox from Backup Control."""

import re
import time

from tgcf.accounts import account_label
from tgcf.invite_inbox import PAUSE_SECONDS, PAUSE_STATE_FILE, read_invite_pause_until
from tgcf.state_store import atomic_json, locked, read_json


def render_invite_inbox(st, root, accounts):
    with st.expander('Invite inbox'):
        st.caption(
            'The three accounts check their joined groups and channels every six hours. '
            'An invite already in the inbox is skipped, including copies found by another account.'
        )
        st.caption('Give each saved account permission to post in the destination.')

        config_path = root / '.tgcf_invite_inbox.json'
        try:
            config = read_json(config_path, {})
            status = read_json(root / '.tgcf_invite_inbox_status.json', {})
            paused_until = read_invite_pause_until(root)
        except (OSError, ValueError):
            st.error('Could not read the invite inbox settings or status.')
            return

        paused = paused_until is not None
        if paused:
            resume_at = time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(paused_until))
            st.info(f'Invite scans are paused. Automatic resume is scheduled for {resume_at}.')
            pause_changed = st.button('Resume now', key='invite_inbox_resume')
            pause_state = {}
        else:
            pause_changed = st.button('Pause for 48 hours', key='invite_inbox_pause',
                                      disabled=not config.get('enabled'))
            pause_state = {'paused_until': time.time() + PAUSE_SECONDS}
        if pause_changed:
            try:
                with locked(root):
                    atomic_json(root / PAUSE_STATE_FILE, pause_state)
            except OSError:
                st.error('Could not update the invite inbox pause.')
            else:
                st.experimental_rerun()

        with st.form('invite_inbox_settings'):
            enabled = st.checkbox('Enable invite inbox', value=bool(config.get('enabled')))
            destination = st.text_input('Destination chat ID', value=str(config.get('destination') or ''))
            st.caption('Find the chat ID under Connections → Chat & channel list.')
            label = st.text_input('Destination name', value=config.get('label') or 'Invites')
            topic = st.text_input('Forum topic ID (optional)', value=str(config.get('topic') or ''))
            save = st.form_submit_button('Save invite inbox')

        if save:
            destination = destination.strip()
            topic = topic.strip()
            if not enabled and not destination and not config:
                st.info('Enter the destination chat ID to set up the invite inbox.')
                return
            if not re.fullmatch(r'-[0-9]{1,19}', destination) or not -(2**63) < int(destination) < 0:
                st.error('Enter the negative numeric ID of a Telegram group or channel.')
                return
            if topic and (not re.fullmatch(r'[0-9]{1,10}', topic) or not 0 < int(topic) < 2**31):
                st.error('Enter a positive numeric forum topic ID or leave it blank.')
                return
            config = {
                'enabled': enabled,
                'destination': int(destination),
                'label': label.strip() or 'Invites',
                'topic': int(topic) if topic else None,
            }
            try:
                with locked(root):
                    atomic_json(config_path, config)
            except OSError:
                st.error('Could not save the invite inbox settings.')
                return
            st.success('Invite inbox settings saved.')

        if not config.get('enabled'):
            st.caption('Invite inbox is off.')
        elif not status or bool(status.get('paused_until')) != paused:
            st.caption('Waiting for the invite worker to pick up the settings.')
        else:
            next_check_at = status.get('next_check_at')
            overdue = bool(not paused and next_check_at and time.time() > next_check_at + 600)
            state = 'Report overdue' if overdue else str(status.get('state', 'unknown')).replace('_', ' ').capitalize()
            st.write('Invite worker · ' + state)
            if overdue:
                st.warning('The scheduled check has not reported yet. Check the invite worker logs.')
            elif not paused and status.get('detail'):
                st.caption(str(status['detail']))
            for account, account_state in status.get('accounts', {}).items():
                st.caption(account_label(accounts, account) + ' · ' + str(account_state).replace('_', ' '))
            st.caption(f"Messages copied · {status.get('copied', 0)}")
            if status.get('updated_at'):
                updated = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(status['updated_at']))
                st.caption('Last worker report · ' + updated)
            if not paused and next_check_at:
                next_check = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_check_at))
                st.caption('Next scheduled check · ' + next_check)
