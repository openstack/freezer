# Copyright 2015 Hewlett-Packard
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


import configparser
import copy
import datetime
import os
import subprocess
import tempfile
import time
import typing

from apscheduler.jobstores.base import JobLookupError
from freezer.common import constants
from freezer.scheduler import arguments
from freezer.utils import utils
from oslo_config import cfg
from oslo_log import log
from oslo_serialization import jsonutils as json
from oslo_utils import timeutils


CONF = cfg.CONF
LOG = log.getLogger(__name__)


class StopState(object):

    @staticmethod
    def stop(job, doc):
        # doc is adopted by process_event; re-assigning it here would
        # discard the preserved runtime state.
        job.event = Job.NO_EVENT
        job.job_doc_status = Job.STOP_STATUS
        job.scheduler.update_job_metadata(
            job.id, job.job_doc,
            user_credentials=job.job_doc.get('user_credentials', {}))
        return Job.NO_EVENT

    @staticmethod
    def abort(job, doc):
        return StopState.stop(job, doc)

    @staticmethod
    def start(job, doc):
        # doc is adopted by process_event; re-assigning it here would
        # discard the preserved runtime state.
        job.event = Job.NO_EVENT
        job.job_doc_status = Job.STOP_STATUS
        job.schedule()
        job.scheduler.update_job_metadata(
            job.id, job.job_doc,
            user_credentials=job.job_doc.get('user_credentials', {}))
        return Job.NO_EVENT

    @staticmethod
    def remove(job):
        job.unschedule()
        job.job_doc_status = Job.REMOVED_STATUS
        return Job.NO_EVENT


class ScheduledState(object):

    @staticmethod
    def stop(job, doc):
        job.unschedule()
        job.scheduler.update_job_metadata(
            job.id, job.job_doc,
            user_credentials=job.job_doc.get('user_credentials', {}))
        return Job.STOP_EVENT

    @staticmethod
    def abort(job, doc):
        return StopState.stop(job, doc)

    @staticmethod
    def start(job, doc):
        job.event = Job.NO_EVENT
        job.scheduler.update_job_metadata(
            job.id, job.job_doc,
            user_credentials=job.job_doc.get('user_credentials', {}))
        return Job.NO_EVENT

    @staticmethod
    def remove(job):
        job.unschedule()
        job.job_doc_status = Job.REMOVED_STATUS
        return Job.NO_EVENT


class RunningState(object):

    @staticmethod
    def stop(job, doc):
        job.event = Job.STOP_EVENT
        return Job.NO_EVENT

    @staticmethod
    def abort(job, doc):
        job.event = Job.ABORT_EVENT
        job.scheduler.update_job_metadata(job.id, job.job_doc)
        return Job.ABORTED_RESULT

    @staticmethod
    def start(job, doc):
        job.event = Job.NO_EVENT
        job.scheduler.update_job_metadata(
            job.id, job.job_doc,
            user_credentials=job.job_doc.get('user_credentials', {}))
        return Job.NO_EVENT

    @staticmethod
    def remove(job):
        job.event = Job.REMOVE_EVENT
        return Job.NO_EVENT


class Job(object):

    NO_EVENT = ''
    STOP_EVENT = 'stop'
    START_EVENT = 'start'
    ABORT_EVENT = 'abort'
    REMOVE_EVENT = 'remove'

    STOP_STATUS = 'stop'
    SCHEDULED_STATUS = 'scheduled'
    RUNNING_STATUS = 'running'
    REMOVED_STATUS = 'removed'
    COMPLETED_STATUS = 'completed'

    FAIL_RESULT = 'fail'
    SUCCESS_RESULT = 'success'
    ABORTED_RESULT = 'aborted'

    TIME_NULL = -1

    # Backoff for retrying a firing that lost the coordination lock:
    # 60s, 120s, 240s, ... capped at LOCK_RETRY_MAX_SECONDS.
    LOCK_RETRY_BASE_SECONDS = 60
    LOCK_RETRY_MAX_SECONDS = 3600

    # job_schedule keys the scheduler owns at runtime rather than the job
    # definition, so they must survive a refresh from the API.
    RUNTIME_SCHEDULE_KEYS: tuple[str, ...] = ('status', 'result',
                                              'time_started', 'time_ended',
                                              'current_pid')

    # The trigger comparison additionally ignores 'event': it is a command
    # from the API, not part of the schedule, so it must not read as a
    # change. It is deliberately absent from RUNTIME_SCHEDULE_KEYS, since
    # preserving it would stop commands from ever being delivered.
    NON_TRIGGER_SCHEDULE_KEYS: frozenset[str] = frozenset(
        RUNTIME_SCHEDULE_KEYS) | {'event'}

    @staticmethod
    def create(scheduler, executable, job_doc):
        job = Job(scheduler, executable, job_doc)
        if job.job_doc_status in ['running', 'scheduled']:
            LOG.warning('Resetting {0} status from job {1}'
                        .format(job.job_doc_status, job.id))
        if job.job_doc_status == 'stop' and not job.event:
            LOG.info('Job {0} was stopped.'.format(job.id))
            job.event = Job.STOP_EVENT
        elif not job.event:
            LOG.info('Autostart Job {0}'.format(job.id))
            job.event = Job.START_EVENT
        return job

    def __init__(self, scheduler, executable, job_doc):
        self.scheduler = scheduler
        self.executable = executable
        self.job_doc = job_doc
        self.process = None
        self.state = StopState
        self._lock_retry_attempts = 0

    @property
    def _lock_retry_id(self):
        return '{0}-lock-retry'.format(self.id)

    def remove(self):
        with self.scheduler.lock:
            # delegate to state object
            LOG.info('REMOVE job {0}'.format(self.id))
            self.state.remove(self)

    @property
    def id(self):
        return self.job_doc['job_id']

    @property
    def session_id(self):
        return self.job_doc.get('session_id', '')

    @session_id.setter
    def session_id(self, value):
        self.job_doc['session_id'] = value

    @property
    def session_tag(self):
        return self.job_doc.get('session_tag', 0)

    @session_tag.setter
    def session_tag(self, value):
        self.job_doc['session_tag'] = value

    @property
    def event(self):
        return self.job_doc['job_schedule'].get('event', '')

    @event.setter
    def event(self, value):
        self.job_doc['job_schedule']['event'] = value

    @property
    def job_doc_status(self):
        return self.job_doc['job_schedule'].get('status', '')

    @job_doc_status.setter
    def job_doc_status(self, value):
        self.job_doc['job_schedule']['status'] = value

    @property
    def result(self):
        return self.job_doc['job_schedule'].get('result', '')

    @result.setter
    def result(self, value):
        self.job_doc['job_schedule']['result'] = value

    def can_be_removed(self):
        return self.job_doc_status == Job.REMOVED_STATUS

    def is_running(self):
        return self.state == RunningState

    @staticmethod
    def save_action_to_file(action, f):
        parser = configparser.ConfigParser()
        parser.add_section('action')
        for action_k, action_v in action.items():
            if action_v is not None:
                parser.set('action', action_k, str(action_v))
        parser.write(f)
        f.seek(0)

    @property
    def schedule_date(self):
        return self.job_doc['job_schedule'].get('schedule_date', '')

    @property
    def schedule_interval(self):
        return self.job_doc['job_schedule'].get('schedule_interval', '')

    @property
    def schedule_start_date(self):
        return self.job_doc['job_schedule'].get('schedule_start_date', '')

    @property
    def schedule_end_date(self):
        return self.job_doc['job_schedule'].get('schedule_end_date', '')

    @property
    def schedule_cron_fields(self):
        cron_fields = ['year', 'month', 'day', 'week', 'day_of_week',
                       'hour', 'minute', 'second']
        cron_schedule = {}
        for cron in self.job_doc['job_schedule'].keys():
            if cron.startswith('schedule_'):
                cron_key = cron.split('_', 1)[1]
                cron_schedule.update({
                    cron_key: self.job_doc['job_schedule'][cron]})
        return {key: value
                for key, value in cron_schedule.items()
                if key in cron_fields}

    @property
    def scheduled(self):
        return self.scheduler.is_scheduled(self.id)

    def get_schedule_args(self):
        def get_start_date(date):
            now = timeutils.utcnow(True)
            start_date = now + datetime.timedelta(0, 2, 0)
            if utils.date_to_timestamp(date) > int(now.timestamp()):
                start_date = timeutils.parse_isotime(date)
            return start_date

        def get_end_date(start, end):
            end_date = timeutils.parse_isotime(end)
            if utils.date_to_timestamp(start) > utils.date_to_timestamp(end):
                end_date = None
            return end_date
        kwargs_date = {}
        if self.schedule_start_date:
            kwargs_date.update({
                'start_date': get_start_date(self.schedule_start_date)
            })
            if self.schedule_end_date:
                end_date = get_end_date(self.schedule_start_date,
                                        self.schedule_end_date)
                kwargs_date.update({
                    'end_date': end_date
                })

        if self.schedule_date:
            return {'trigger': 'date',
                    'run_date': self.schedule_date}
        elif self.schedule_interval:
            kwargs = {'trigger': 'interval'}
            kwargs.update(kwargs_date)
            if self.schedule_interval == 'continuous':
                kwargs.update({'seconds': 1})
            else:
                val, unit = self.schedule_interval.split(' ')
                kwargs.update({unit: int(val)})
            return kwargs
        elif self.schedule_cron_fields:
            kwargs = {'trigger': 'cron'}
            kwargs.update(kwargs_date)
            cron_fields = self.schedule_cron_fields
            kwargs.update(cron_fields)
            return kwargs
        else:
            # no scheduling information, schedule to start within a few seconds
            return {'trigger': 'date',
                    'run_date': datetime.datetime.now() +
                    datetime.timedelta(0, 2, 0)}

    @staticmethod
    def _schedule_definition(
            job_schedule: dict[str, typing.Any]) -> dict[str, typing.Any]:
        """The part of job_schedule that determines the trigger."""
        return {key: value for key, value in job_schedule.items()
                if key not in Job.NON_TRIGGER_SCHEDULE_KEYS}

    def refresh_job_doc(self, job_doc: dict[str, typing.Any]) -> bool:
        """Adopt the definition carried by a freshly fetched job doc.

        This is the only path by which a definition changed through the
        API reaches a job that is already scheduled. ``job_doc`` is as
        returned by the API or read from the jobs directory.

        Returns True if the scheduling parameters changed, meaning an
        already-armed job has to be re-armed with the new trigger.
        """
        if not job_doc or job_doc is self.job_doc:
            return False

        old_schedule = self.job_doc.get('job_schedule', {})
        # Copy so later runtime mutations don't write through into the
        # list the caller polled.
        new_doc = copy.deepcopy(job_doc)
        new_schedule = new_doc.setdefault('job_schedule', {})
        for key in self.RUNTIME_SCHEDULE_KEYS:
            if key in old_schedule:
                new_schedule[key] = old_schedule[key]

        schedule_changed = (self._schedule_definition(new_schedule) !=
                            self._schedule_definition(old_schedule))
        self.job_doc = new_doc
        return schedule_changed

    def reschedule(self) -> None:
        LOG.info('Job {0} schedule changed, re-arming'.format(self.id))
        self.unschedule()
        self.schedule()

    def process_event(self, job_doc):
        with self.scheduler.lock:
            # Unconditionally: a job with no pending event never enters the
            # loop below and would otherwise never see the update.
            schedule_changed = self.refresh_job_doc(job_doc)

            next_event = job_doc['job_schedule'].get('event', '')
            # Re-arming a running job would churn its state mid-execution;
            # a starting one is armed by StopState.start, and one being
            # stopped or removed is on its way out.
            if (schedule_changed and self.state is ScheduledState and
                    next_event not in (Job.STOP_EVENT, Job.ABORT_EVENT,
                                       Job.REMOVE_EVENT)):
                self.reschedule()

            while next_event:
                if next_event == Job.STOP_EVENT:
                    if isinstance(self.state(), StopState):
                        LOG.info('JOB {0} event: STOP'.format(self.id))
                    next_event = self.state.stop(self, job_doc)
                elif next_event == Job.START_EVENT:
                    LOG.info('JOB {0} event: START'.format(self.id))
                    next_event = self.state.start(self, job_doc)
                elif next_event == Job.ABORT_EVENT:
                    LOG.info('JOB {0} event: ABORT'.format(self.id))
                    next_event = self.state.abort(self, job_doc)
                elif next_event == Job.ABORTED_RESULT:
                    LOG.info('JOB {0} aborted.'.format(self.id))
                    break

    def process_agent_output(self, output_string):
        """
        Process action execution output string from freezer-agent
        :param output_string: stdout serialized to json string
        """
        try:
            metadata = json.loads(output_string)
            if metadata and self.scheduler:
                metadata['job_id'] = self.id
                self.scheduler.process_agent_result(
                    metadata,
                    user_credentials=self.job_doc.get('user_credentials', {}))
                LOG.info("Job {0}, freezer agent output processed"
                         .format(self.id))
        except Exception as e:
            LOG.error('agent output processing error: {0}'.format(e))

    def execute_job_action(self, job_action):
        max_tries = (int(job_action.get('max_retries', 0)) + 1)
        tries = max_tries
        freezer_action = job_action.get('freezer_action', {})
        max_retries_interval = int(job_action.get('max_retries_interval', 60))
        action_mode = freezer_action.get('mode')
        action_name = freezer_action.get('action', '')
        user_credentials = self.job_doc.get('user_credentials', {})
        os_trust_id = user_credentials.get('trust_id')
        if os_trust_id:
            freezer_action['os_trust_id'] = os_trust_id

        # The backups of these modes record the id of their freezer-api
        # record, which removing them reports for it to be deleted.
        if action_name == 'backup' \
                and action_mode in ('cindernative', 'cinder'):
            if not freezer_action.get('backup_id'):
                vol_id_key = '{0}_vol_id'.format(action_mode)
                initial_doc = {
                    'status': constants.BackupStatus.CREATING,
                    'mode': action_mode,
                    'action': 'backup',
                    'backup_media': action_mode,
                    'backup_name': freezer_action.get('backup_name'),
                    'container': freezer_action.get('container'),
                    vol_id_key: freezer_action.get(vol_id_key),
                    'time_stamp': int(time.time()),
                }
                try:
                    backup_id = self.scheduler.create_backup_record(
                        initial_doc,
                        project_id=self.job_doc.get('project_id'),
                        user_credentials=user_credentials
                    )
                    if backup_id:
                        freezer_action['backup_id'] = backup_id
                except Exception as e:
                    LOG.warning("Failed to pre-create backup record in "
                                "freezer-api: %s", e)

        while tries:
            with tempfile.NamedTemporaryFile(mode='w',
                                             delete=False) as config_file:
                self.save_action_to_file(freezer_action, config_file)
                config_file_name = config_file.name
                freezer_command = '{0} --metadata-out - --config {1}'.\
                    format(self.executable, config_file.name)

                agent_env = os.environ.copy()
                for opt in arguments.build_os_options():
                    val = getattr(CONF.service_auth, opt.dest, None)
                    if val:
                        agent_env[opt.dest.upper()] = str(val)

                if os_trust_id:
                    agent_env['OS_TRUST_ID'] = str(os_trust_id)
                    # When using a trust, project scoping shouldn't be used
                    for project_opt in ['OS_PROJECT_NAME', 'OS_PROJECT_ID',
                                        'OS_PROJECT_DOMAIN_NAME',
                                        'OS_PROJECT_DOMAIN_ID']:
                        agent_env.pop(project_opt, None)

                if CONF.scheduler.insecure:
                    agent_env['OS_INSECURE'] = 'True'

                self.process = subprocess.Popen(freezer_command.split(),
                                                stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE,
                                                text=True,
                                                env=agent_env)

                # store the pid for this process in the api
                try:
                    self.job_doc['job_schedule']['current_pid'] = \
                        self.process.pid

                    self.scheduler.update_job_metadata(
                        self.job_doc['job_id'],
                        self.job_doc,
                        user_credentials=user_credentials)
                except Exception as error:
                    LOG.error("Error saving the process id {}".format(error))

                output, error = self.process.communicate()
                # ensure the tempfile gets deleted
                utils.delete_file(config_file_name)

            if error:
                if self.process.returncode != 0:
                    LOG.error("Freezer client error: {0}".format(error))
                else:
                    LOG.warning(
                        "Freezer client warnings: {0}".format(error))

            if output:
                self.process_agent_output(output)

            if self.process.returncode == -15:
                # This means the job action was aborted by the scheduler
                LOG.warning('Freezer-agent was killed by the scheduler. '
                            'Cleanup should be done manually: container, '
                            'mountpoint and lvm snapshots.')
                return Job.ABORTED_RESULT

            elif self.process.returncode:
                # ERROR
                tries -= 1
                if tries:
                    LOG.warning('Job {0} failed {1} action,'
                                ' retrying in {2} seconds'
                                .format(self.id, action_name,
                                        max_retries_interval))
                    time.sleep(max_retries_interval)
            else:
                # SUCCESS
                LOG.info('Job {0} action {1}'
                         ' returned success exit code'.
                         format(self.id, action_name))
                return Job.SUCCESS_RESULT
        LOG.error('Job {0} action {1} failed after {2} tries'
                  .format(self.id, action_name, max_tries))

        return Job.FAIL_RESULT

    def contains_exec(self):
        jobs = self.job_doc.get('job_actions')
        for job in jobs:
            freezer_action = job.get('freezer_action')
            action = freezer_action.get('action')
            if action == 'exec':
                return True
        return False

    def update_job_schedule_doc(self, **kwargs):
        """
        Updates the job_schedule section of the job doc with the
        provided keyword args. No checks about accepted key/values
        are being made here since they may vary in the future.

        :param kwargs: keyword args to add
        :return: None
        """
        job_schedule = self.job_doc['job_schedule']
        job_schedule.update(kwargs)

    def execute(self):
        with self.scheduler.job_lock(self.id) as may_run:
            if may_run:
                self._lock_retry_attempts = 0
                self._cancel_lock_retry()
                return self._execute()
        # Do not consume the firing silently: a run-once ('date') trigger
        # would be lost forever, and a recurring trigger may not fire
        # again for a long time. Re-arm a retry (own id, so a recurring
        # trigger under self.id is never overwritten) with exponential
        # backoff, unless the job's own schedule will beat it there
        # anyway.
        LOG.info('Job {0} skipped: coordination lock unavailable'
                 .format(self.id))
        self._schedule_lock_retry()

    def _schedule_lock_retry(self):
        delay = min(self.LOCK_RETRY_BASE_SECONDS *
                    (2 ** self._lock_retry_attempts),
                    self.LOCK_RETRY_MAX_SECONDS)
        # Stop growing the exponent once the cap is reached; otherwise
        # _lock_retry_attempts (only reset on a successful run) would
        # climb without bound during a long outage.
        if delay < self.LOCK_RETRY_MAX_SECONDS:
            self._lock_retry_attempts += 1
        retry_at = (datetime.datetime.now(datetime.timezone.utc) +
                    datetime.timedelta(seconds=delay))

        scheduled_job = self.scheduler.get_job(self.id)
        next_natural_run = (
            scheduled_job.next_run_time if scheduled_job else None)
        if next_natural_run is not None and next_natural_run <= retry_at:
            # The job's own trigger fires sooner than our backoff would
            # retry it; nothing to do.
            return

        try:
            self.scheduler.add_job(
                self.execute, 'date', id=self._lock_retry_id,
                executor='threadpool',
                misfire_grace_time=self.LOCK_RETRY_MAX_SECONDS,
                run_date=retry_at, replace_existing=True)
            LOG.info('Job {0} rescheduled to retry in {1}s'
                     .format(self.id, delay))
        except Exception as e:
            LOG.error('Unable to reschedule job {0}: {1}'
                      .format(self.id, e))

    def _cancel_lock_retry(self):
        try:
            self.scheduler.remove_job(self._lock_retry_id)
        except JobLookupError:
            pass

    def _execute(self):
        result = Job.SUCCESS_RESULT
        with self.scheduler.lock:
            LOG.info('job {0} running'.format(self.id))
            self.state = RunningState
            self.update_job_schedule_doc(status=Job.RUNNING_STATUS,
                                         result="",
                                         time_started=int(time.time()),
                                         time_ended=Job.TIME_NULL)
            self.scheduler.update_job_metadata(
                self.id,
                self.job_doc,
                user_credentials=self.job_doc.get('user_credentials', {}))

        self.start_session()
        # if the job contains exec action and the scheduler passes the
        # parameter --disable-exec job execution should fail
        if self.contains_exec() and CONF.disable_exec:
            LOG.info("Job {0} failed because it contains exec action "
                     "and exec actions are disabled by scheduler"
                     .format(self.id))
            self.result = Job.FAIL_RESULT
            self.finish()
            return

        for job_action in self.job_doc.get('job_actions', []):
            if job_action.get('mandatory', False) or \
                    (result == Job.SUCCESS_RESULT):

                action_result = self.execute_job_action(job_action)
                if action_result in [Job.FAIL_RESULT, Job.ABORTED_RESULT]:
                    result = action_result

            else:
                freezer_action = job_action.get('freezer_action', {})
                action_name = freezer_action.get('action', '')
                LOG.warning("skipping {0} action".
                            format(action_name))
        self.result = result
        self.finish()

    def finish(self):
        self.update_job_schedule_doc(time_ended=int(time.time()))
        self.end_session(self.result)
        with self.scheduler.lock:
            if self.event == Job.REMOVE_EVENT:
                self.unschedule()
                self.job_doc_status = Job.REMOVED_STATUS
                return

            if not self.scheduled:
                self.job_doc_status = Job.COMPLETED_STATUS
                self.state = StopState
                self.scheduler.update_job_metadata(
                    self.id, self.job_doc,
                    user_credentials=self.job_doc.get('user_credentials', {}))
                return

            if self.event in [Job.STOP_EVENT, Job.ABORT_EVENT]:
                self.unschedule()
                self.job_doc_status = Job.COMPLETED_STATUS
                self.scheduler.update_job_metadata(
                    self.id, self.job_doc,
                    user_credentials=self.job_doc.get('user_credentials', {}))
            else:
                self.job_doc_status = Job.SCHEDULED_STATUS
                self.state = ScheduledState
                self.scheduler.update_job_metadata(
                    self.id,
                    self.job_doc,
                    user_credentials=self.job_doc.get('user_credentials', {}))

    def start_session(self):
        if not self.session_id:
            return
        retry = 5
        while retry:
            try:
                resp = self.scheduler.start_session(self.session_id,
                                                    self.id,
                                                    self.session_tag)
                if resp['result'] == 'success':
                    self.session_tag = resp['session_tag']
                    self.job_doc['session_tag'] = self.session_tag
                    return
            except Exception as e:
                LOG.error('Error while starting session {0}. {1}'.
                          format(self.session_id, e))
            LOG.warning('Retrying to start session {0}'.
                        format(self.session_id))
            retry -= 1
        LOG.error('Unable to start session {0}'.format(self.session_id))

    def end_session(self, result):
        if not self.session_id:
            return
        retry = 5
        while retry:
            try:
                resp = self.scheduler.end_session(self.session_id,
                                                  self.id,
                                                  self.session_tag,
                                                  result)
                if resp['result'] == 'success':
                    return
            except Exception as e:
                LOG.error('Error while ending session {0}. {1}'.
                          format(self.session_id, e))
            LOG.warning('Retrying to end session {0}'.
                        format(self.session_id))
            retry -= 1
        LOG.error('Unable to end session {0}'.format(self.session_id))

    def schedule(self):
        try:
            kwargs = self.get_schedule_args()
            self.scheduler.add_job(self.execute, id=self.id,
                                   executor='threadpool',
                                   misfire_grace_time=3600, **kwargs)
        except Exception as e:
            LOG.error("Unable to schedule job {0}: {1}".
                      format(self.id, e))

        LOG.info('scheduler job with parameters {0}'.format(kwargs))

        if self.scheduled:
            self.job_doc_status = Job.SCHEDULED_STATUS
            self.state = ScheduledState
        else:
            # job not scheduled or already started and waiting for lock
            self.job_doc_status = Job.COMPLETED_STATUS
            self.state = StopState

    def unschedule(self):
        try:
            # already executing job are not present in the apscheduler list
            self.scheduler.remove_job(job_id=self.id)
        except Exception:
            pass
        self.event = Job.NO_EVENT
        self.job_doc_status = Job.STOP_STATUS
        self.state = StopState

    def terminate(self):
        if self.process:
            self.process.terminate()

    def kill(self):
        if self.process:
            self.process.kill()

    def check_capabilities(self):
        """Check if the requested capabilities are available.

        :return: True if the job can be executed on this node
        :rtype: bool
        """
        capabilities = [
            (CONF.capabilities.supported_actions, 'action'),
            (CONF.capabilities.supported_modes, 'mode'),
            (CONF.capabilities.supported_storages, 'storage'),
            (CONF.capabilities.supported_engines, 'engine_name'),
        ]
        actions = self.job_doc.get('job_actions')
        for action in actions:
            for supported_values, key in capabilities:
                freezer_action = action.get('freezer_action')
                requested_value = freezer_action.get(key, None)
                if requested_value and requested_value not in supported_values:
                    return False
        return True
