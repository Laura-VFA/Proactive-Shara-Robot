import logging
from datetime import datetime, timedelta
from threading import Event, Thread

from .cloud.utils import load_json, save_json
from .cloud.user_summary_openai_api import summarize_user_profile


class UserSummaryUpdaterService:
    def __init__(
        self,
        callback,
        update_interval_hours=24, # Time interval in hours for the user summary update
        daily_update_hour=13, # Hour of the day (0-23) when the daily update should be triggered
        daily_update_minute=50, # Minute of the hour (0-59) when the daily update should be triggered
        retry_delay_minutes=5, # Delay in minutes before retrying a failed update
        max_retry_attempts=1 # Maximum number of retry attempts for failed updates
    ) -> None:
        self.logger = logging.getLogger('UserSummaryUpdater')
        self.logger.setLevel(logging.DEBUG)

        self.callback = callback

        self.update_interval_hours = update_interval_hours
        self.daily_update_hour = daily_update_hour
        self.daily_update_minute = daily_update_minute
        self.retry_delay_minutes = retry_delay_minutes
        self.max_retry_attempts = max_retry_attempts
        self.retry_attempts = 0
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
                    self.retry_attempts = 0
                    self.next_update_time = self._calculate_next_update_time(datetime.now())
                    self.logger.info(f'Next user summary update scheduled at {self.next_update_time}')
                except Exception as e: 
                    self.logger.error(f'Could not trigger user summary update event. {str(e)}')

                    if self.retry_attempts < self.max_retry_attempts: # Retry if the maximum number of attempts has not been reached
                        self.retry_attempts += 1
                        self.next_update_time = datetime.now() + timedelta(minutes=self.retry_delay_minutes)
                        self.logger.warning(
                            f'Retrying user summary update in {self.retry_delay_minutes} minutes '
                            f'({self.retry_attempts}/{self.max_retry_attempts}) at {self.next_update_time}'
                        )
                    else: # If the maximum number of attempts has been reached, log an error and schedule the next update for the next day
                        self.retry_attempts = 0
                        self.next_update_time = self._calculate_next_update_time(datetime.now())
                        self.logger.error(f'Max retry attempts reached. Next daily attempt at {self.next_update_time}')

    def run_update_now(self):
        current_conversations_dict = load_json('files/current_conversations_db.json', {})

        updated_users = []
        remaining_current_conversations = {}

        if not current_conversations_dict:
            self.logger.info('No current conversations to summarize')
        else:
            users_summaries = load_json('files/users_summaries.json', {})

            for username, messages in current_conversations_dict.items():
                summarized_ok = False

                if username and messages:
                    previous_summary = users_summaries.get(username, '')
                    updated_summary = None

                    try:
                        updated_summary = summarize_user_profile(username, previous_summary, messages)
                    except Exception as e:
                        self.logger.warning(f'Could not summarize user {username}. {str(e)}')

                    if updated_summary:
                        users_summaries[username] = updated_summary
                        updated_users.append(username)
                        summarized_ok = True

                if messages and not summarized_ok:
                    remaining_current_conversations[username] = messages # Keep messages if summarization failed

            save_json('files/users_summaries.json', users_summaries)
            save_json('files/current_conversations_db.json', remaining_current_conversations)

        pending_users = len(remaining_current_conversations)
        self.logger.info(f'User summaries updated for {len(updated_users)} users and {pending_users} users kept for retry')
        return updated_users
