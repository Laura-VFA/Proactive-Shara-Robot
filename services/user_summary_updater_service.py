import logging
import os
from datetime import datetime, timedelta
from threading import Event, Thread

from .cloud.utils import load_json, save_json
from .cloud.user_summary_openai_api import summarize_user_profile


BACKUPS_TO_KEEP = 7  # Number of dated summaries backups to keep
SUMMARIES_FILE = 'files/memory/users_summaries.json'
CONVERSATIONS_FILE = 'files/memory/current_conversations_db.json'
BACKUPS_DIR = 'files/memory/backups'
LAST_RUN_FORMAT = '%d-%m-%Y %H:%M'


class UserSummaryUpdaterService:
    def __init__(
        self,
        callback,
        update_interval=timedelta(days=1), # Time interval for the user summary update
        daily_update_hour=23, # Hour of the day (0-23) when the daily update should be triggered
        daily_update_minute=59, # Minute of the hour (0-59) when the daily update should be triggered
    ) -> None:
        self.logger = logging.getLogger('UserSummaryUpdater')
        self.logger.setLevel(logging.DEBUG)

        self.callback = callback

        self.update_interval = update_interval
        self.daily_update_hour = daily_update_hour
        self.daily_update_minute = daily_update_minute
        self.next_update_time = self._calculate_next_update_time(datetime.now())
        self.last_run = self._load_last_run() # None if the summaries file does not exist yet

        self.stopped = Event()
        self._thread = None

        self.logger.info('Ready')

    def _calculate_next_update_time(self, now):
        ''' Calculate the next update time based on the current time and the configured update hour and minute.
        It sets the next update time to the next occurrence of the configured daily update time. If the current time is past the configured time, it schedules for the next day. '''
        
        next_time = now.replace(hour=self.daily_update_hour, minute=self.daily_update_minute, second=0, microsecond=0)
        if now >= next_time:
            next_time = next_time + self.update_interval
        return next_time

    def _load_last_run(self):
        try:
            return datetime.strptime(load_json(SUMMARIES_FILE, {}).get('last_run'), LAST_RUN_FORMAT)
        except (TypeError, ValueError): # Missing or malformed last_run
            return None

    def is_update_pending(self):
        ''' Check if the last scheduled update time passed without an update (e.g. the robot was turned off at that time).
        Without a previous run (first use of the robot) there is nothing to catch up, so it waits for the next scheduled update. '''
        if self.last_run is None: # No previous run, so no pending update
            return False

        last_scheduled_time = self.next_update_time - self.update_interval
        pending = self.last_run < last_scheduled_time
        if pending:
            self.logger.info(f'Missed user summary update (scheduled at {last_scheduled_time}, last run at {self.last_run}). Catching up now')
        return pending

    def start(self):
        self.stopped.clear()
        self._thread = Thread(target=self._run)
        self._thread.start()

    def stop(self):
        self.stopped.set()

        if self._thread is not None and self._thread.is_alive():
            self._thread.join()

        self.logger.info('Stopped')

    def _run(self):
        self.logger.info('Started')

        while not self.stopped.is_set():
            now = datetime.now()
            wait_seconds = (self.next_update_time - now).total_seconds()

            if wait_seconds > 0:
                self.stopped.wait(wait_seconds)
            else:
                try:
                    self.logger.info('Nightly update time reached. Triggering update event')
                    self.callback('update_user_summary')
                except Exception as e:
                    self.logger.error(f'Could not trigger user summary update event. {str(e)}')

                self.next_update_time = self._calculate_next_update_time(datetime.now())
                self.logger.info(f'Next user summary update scheduled at {self.next_update_time}')

    def _backup_summaries(self, users_summaries):
        ''' Save a dated backup of the summaries and remove the oldest ones. --- ONLY FOR TESTING PURPOSES ---'''
        os.makedirs(BACKUPS_DIR, exist_ok=True)
        save_json(os.path.join(BACKUPS_DIR, f"users_summaries_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.json"), users_summaries)

        backups = sorted(f for f in os.listdir(BACKUPS_DIR) if f.startswith('users_summaries_') and f.endswith('.json'))
        for old_backup in backups[:-BACKUPS_TO_KEEP]:
            os.remove(os.path.join(BACKUPS_DIR, old_backup))

    def _set_last_run(self):
        ''' Store the current time as the last run and return it formatted to save it in the file. '''
        self.last_run = datetime.now().replace(second=0, microsecond=0)
        return self.last_run.strftime(LAST_RUN_FORMAT)

    def run_update_now(self):
        current_conversations = load_json(CONVERSATIONS_FILE, {})
        updated_users = []
        summaries_data = load_json(SUMMARIES_FILE, {})

        if not current_conversations:
            self.logger.info('No current conversations to summarize')

            # Update the last run time even if there are no conversations to summarize, so that the next scheduled update will be in the future
            summaries_data['last_run'] = self._set_last_run()
            save_json(SUMMARIES_FILE, summaries_data)
            return updated_users

        users_summaries = summaries_data.setdefault('users', {})
        self._backup_summaries(summaries_data)  # Backup before modifying anything

        summarized_counts = {}  # username -> number of messages that were summarized

        for username, messages in current_conversations.items():
            if not (username and messages):
                continue

            try:
                users_summaries[username] = summarize_user_profile(
                    username, users_summaries.get(username, {}), messages
                )
                summarized_counts[username] = len(messages)
                updated_users.append(username)
            except Exception as e:
                self.logger.warning(f'Could not summarize user {username}. {str(e)}')

        summaries_data['last_run'] = self._set_last_run()
        save_json(SUMMARIES_FILE, summaries_data)

        # Reload the file and remove ONLY the messages that were summarized,
        # keeping any message that arrived while the OpenAI call was running
        latest_conversations = load_json(CONVERSATIONS_FILE, {})
        for username, count in summarized_counts.items():
            remaining_messages = latest_conversations.get(username, [])[count:]
            if remaining_messages:
                latest_conversations[username] = remaining_messages
            else:
                latest_conversations.pop(username, None)
        save_json(CONVERSATIONS_FILE, latest_conversations)

        self.logger.info(
            f'User summaries updated for {len(updated_users)} users; '
            f'{len(latest_conversations)} users with pending conversations'
        )
        return updated_users
