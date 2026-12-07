import logging
import os
from datetime import datetime, timedelta
from threading import Event, Thread

from .cloud.utils import load_json, save_json
from .cloud.user_summary_openai_api import summarize_user_profile


BACKUPS_TO_KEEP = 7  # Number of dated summaries backups to keep


class UserSummaryUpdaterService:
    def __init__(
        self,
        callback,
        update_interval_hours=24, # Time interval in hours for the user summary update
        daily_update_hour=10, # Hour of the day (0-23) when the daily update should be triggered
        daily_update_minute=14, # Minute of the hour (0-59) when the daily update should be triggered
    ) -> None:
        self.logger = logging.getLogger('UserSummaryUpdater')
        self.logger.setLevel(logging.DEBUG)

        self.callback = callback

        self.update_interval_hours = update_interval_hours
        self.daily_update_hour = daily_update_hour
        self.daily_update_minute = daily_update_minute
        self.next_update_time = self._calculate_next_update_time(datetime.now())

        self.stopped = Event()
        self._thread = None

        self.logger.info('Ready')

    def _calculate_next_update_time(self, now):
        ''' Calculate the next update time based on the current time and the configured update hour and minute.
        It sets the next update time to the next occurrence of the configured daily update time. If the current time is past the configured time, it schedules for the next day. '''
        
        next_time = now.replace(hour=self.daily_update_hour, minute=self.daily_update_minute, second=0, microsecond=0)
        if now >= next_time:
            next_time = next_time + timedelta(hours=self.update_interval_hours)
        return next_time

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

    def _backup_summaries(self, users_summaries, backups_dir):
        ''' Save a dated backup of the summaries and remove the oldest ones. --- ONLY FOR TESTING PURPOSES ---'''
        os.makedirs(backups_dir, exist_ok=True)
        save_json(os.path.join(backups_dir, f"users_summaries_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.json"), users_summaries)

        backups = sorted(f for f in os.listdir(backups_dir) if f.startswith('users_summaries_') and f.endswith('.json'))
        for old_backup in backups[:-BACKUPS_TO_KEEP]:
            os.remove(os.path.join(backups_dir, old_backup))

    def run_update_now(self):
        conversations_file = 'files/memory/current_conversations_db.json'
        summaries_file = 'files/memory/users_summaries.json'
        backups_dir = 'files/memory/backups'

        current_conversations = load_json(conversations_file, {})
        updated_users = []

        if not current_conversations:
            self.logger.info('No current conversations to summarize')
            return updated_users

        users_summaries = load_json(summaries_file, {})
        self._backup_summaries(users_summaries, backups_dir)  # Backup before modifying anything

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

        save_json(summaries_file, users_summaries)

        # Reload the file and remove ONLY the messages that were summarized,
        # keeping any message that arrived while the OpenAI call was running
        latest_conversations = load_json(conversations_file, {})
        for username, count in summarized_counts.items():
            remaining_messages = latest_conversations.get(username, [])[count:]
            if remaining_messages:
                latest_conversations[username] = remaining_messages
            else:
                latest_conversations.pop(username, None)
        save_json(conversations_file, latest_conversations)

        self.logger.info(
            f'User summaries updated for {len(updated_users)} users; '
            f'{len(latest_conversations)} users with pending conversations'
        )
        return updated_users
