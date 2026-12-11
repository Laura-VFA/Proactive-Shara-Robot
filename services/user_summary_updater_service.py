import logging
import os
from datetime import datetime, timedelta
from threading import Event, Thread

from .cloud import user_store
from .cloud.utils import save_json
from .cloud.user_summary_openai_api import summarize_user_profile


BACKUPS_TO_KEEP = 7  # Number of dated summaries backups to keep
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
        self.last_run = self._load_last_run() # None if the summaries have never been updated

        self.stopped = Event()
        self._thread = None

        self.logger.info('Ready')

    # ---------------------------------------------------------------------------------------------
    # Schedule
    # ---------------------------------------------------------------------------------------------
    def _calculate_next_update_time(self, now):
        ''' Calculate the next update time based on the current time and the configured update hour and minute.
        It sets the next update time to the next occurrence of the configured daily update time. If the current time is past the configured time, it schedules for the next day. '''

        next_time = now.replace(hour=self.daily_update_hour, minute=self.daily_update_minute, second=0, microsecond=0)
        if now >= next_time:
            next_time = next_time + self.update_interval
        return next_time

    def _load_last_run(self):
        try:
            last_run = datetime.strptime(user_store.get_last_run(), LAST_RUN_FORMAT)
        except (TypeError, ValueError): # Missing or malformed last_run
            last_run = None
        return last_run

    def _set_last_run(self):
        ''' Store the current time as the last run and return it formatted to save it in the file. '''
        self.last_run = datetime.now().replace(second=0, microsecond=0)
        return self.last_run.strftime(LAST_RUN_FORMAT)

    def is_update_pending(self):
        ''' Check if the last scheduled update time passed without an update (e.g. the robot was turned off at that time).
        Without a previous run (first use of the robot) there is nothing to catch up, so it waits for the next scheduled update. '''
        pending = False

        if self.last_run is not None: # Without a previous run there is no pending update
            last_scheduled_time = self.next_update_time - self.update_interval
            pending = self.last_run < last_scheduled_time
            if pending:
                self.logger.info(f'Missed user summary update (scheduled at {last_scheduled_time}, last run at {self.last_run}). Catching up now')

        return pending

    # ---------------------------------------------------------------------------------------------
    # Thread
    # ---------------------------------------------------------------------------------------------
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
            wait_seconds = (self.next_update_time - datetime.now()).total_seconds()

            if wait_seconds > 0:
                self.stopped.wait(wait_seconds)
            else:
                self._trigger_update()

    def _trigger_update(self):
        try:
            self.logger.info('Nightly update time reached. Triggering update event')
            self.callback('update_user_summary')
        except Exception as e:
            self.logger.error(f'Could not trigger user summary update event. {str(e)}')

        self.next_update_time = self._calculate_next_update_time(datetime.now())
        self.logger.info(f'Next user summary update scheduled at {self.next_update_time}')

    # ---------------------------------------------------------------------------------------------
    # Update
    # ---------------------------------------------------------------------------------------------
    def _backup_summaries(self, users_summaries):
        ''' Save a dated backup of the summaries and remove the oldest ones. --- ONLY FOR TESTING PURPOSES ---'''
        os.makedirs(BACKUPS_DIR, exist_ok=True)
        save_json(os.path.join(BACKUPS_DIR, f"users_summaries_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.json"), users_summaries)

        backups = sorted(f for f in os.listdir(BACKUPS_DIR) if f.startswith('users_summaries_') and f.endswith('.json'))
        for old_backup in backups[:-BACKUPS_TO_KEEP]:
            os.remove(os.path.join(BACKUPS_DIR, old_backup))

    def _summarize_users(self, usernames):
        ''' Update and save the summary of each user. A user that fails is skipped (its messages stay for the next update).
        Returns the number of messages that were summarized per user ({username: count}). '''
        summarized_counts = {}

        for username in usernames:
            messages = user_store.load_current_conversations(username)

            if messages:
                try:
                    new_summary = summarize_user_profile(username, user_store.load_summary(username, {}), messages)
                    user_store.save_summary(username, new_summary)
                    summarized_counts[username] = len(messages)
                except Exception as e:
                    self.logger.warning(f'Could not summarize user {username}. {str(e)}')

        return summarized_counts

    def run_update_now(self):
        ''' Summarize the pending conversations of every user. Returns the list of updated users. '''
        pending_users = user_store.users_with_current_conversations()
        summarized_counts = {}  # username -> number of messages that were summarized

        if pending_users:
            # Backup of the summaries that are about to be modified
            self._backup_summaries({'users': {username: user_store.load_summary(username, {}) for username in pending_users}})
            summarized_counts = self._summarize_users(pending_users)
        else:
            self.logger.info('No current conversations to summarize')

        # The last run is updated even if there was nothing to summarize, so that the next scheduled update will be in the future
        user_store.set_last_run(self._set_last_run())

        # Remove ONLY the messages that were summarized,
        # keeping any message that arrived while the OpenAI call was running
        for username, count in summarized_counts.items():
            user_store.remove_first_current_conversations(username, count)

        if pending_users:
            self.logger.info(
                f'User summaries updated for {len(summarized_counts)} users; '
                f'{len(user_store.users_with_current_conversations())} users with pending conversations'
            )

        return list(summarized_counts)
