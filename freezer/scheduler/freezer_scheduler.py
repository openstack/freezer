#!/usr/bin/env python
#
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


import contextlib
import shutil
import sys
import threading
import time
import typing

from apscheduler.schedulers import background
from freezerclient import utils as client_utils
from oslo_config import cfg
from oslo_log import log

from freezer.common import constants
from freezer.scheduler import arguments
from freezer.scheduler import coordination as scheduler_coordination
from freezer.scheduler import scheduler_job
from freezer.scheduler import utils
from freezer.utils import utils as freezer_utils
from freezer.utils import winutils

if winutils.is_windows():
    from freezer.scheduler import win_daemon
else:
    from freezer.scheduler import daemon as linux_daemon

CONF = cfg.CONF
LOG = log.getLogger(__name__)


class FreezerScheduler(object):
    def __init__(self, apiclient, interval, job_path, concurrent_jobs=1,
                 coordinator: typing.Optional[
                     scheduler_coordination.SchedulerCoordinator] = None):
        # config_manager
        self.client = apiclient
        self.coordinator = coordinator
        self.freezerc_executable = shutil.which('freezer-agent')
        if self.freezerc_executable is None:
            # Needed in the case of a non-activated virtualenv
            self.freezerc_executable = shutil.which(
                'freezer-agent', path=':'.join(sys.path))
        LOG.debug('Freezer-agent found at {0}'
                  .format(self.freezerc_executable))
        self.job_path = job_path
        self._client = None
        self.lock = threading.Lock()
        job_defaults = {
            'coalesce': True,
            'max_instances': 1
        }
        executors = {
            'default': {'type': 'threadpool', 'max_workers': 1},
            'threadpool': {'type': 'threadpool',
                           'max_workers': concurrent_jobs}
        }
        self.scheduler = background.BackgroundScheduler(
            job_defaults=job_defaults,
            executors=executors)

        if self.client:
            self.scheduler.add_job(self.poll, 'interval',
                                   seconds=interval, id='api_poll',
                                   executor='default')
            LOG.info("Freezer Scheduler initialized with an API client")
        else:
            LOG.info("Freezer Scheduler initialized in standalone mode")

        self.add_job = self.scheduler.add_job
        self.remove_job = self.scheduler.remove_job
        self.get_job = self.scheduler.get_job
        self.jobs = {}

    def filter_jobs(self, job_doc_list):
        """Filter jobs by supported capabilities.

        :param list[dict] job_doc_list: list of jobs
        :return: list of jobs
        :rtype: list[dict]
        """
        jobs = []
        for job_doc in job_doc_list:
            if CONF.scheduler.centralized_scheduler:
                user_credentials = job_doc.get('user_credentials', {})
                if not user_credentials.get('trust_id'):
                    LOG.error("Job {0} ignored: missing trust_id in "
                              "centralized mode".format(job_doc['job_id']))
                    continue

            job = scheduler_job.Job(self, self.freezerc_executable, job_doc)
            if job.check_capabilities():
                jobs.append(job_doc)
            else:
                LOG.debug(f'Job {job_doc["job_id"]} ignored: not supported')
        return jobs

    def owns_job(self, job_id: str) -> bool:
        """Whether this scheduler should run the given job.

        Always True in standalone mode. In clustered mode, only the member
        that owns the job on the coordination hash ring returns True.
        """
        if not self.coordinator:
            return True
        return self.coordinator.is_owner(job_id)

    def job_lock(self, job_id: str) -> contextlib.AbstractContextManager[bool]:
        """
        Always True in standalone mode; in clustered mode it reflects
        whether the per-job distributed lock was acquired.
        """
        if not self.coordinator:
            return contextlib.nullcontext(True)
        return self.coordinator.job_lock(job_id)

    def get_jobs(self):
        if self.client:
            job_doc_list = self.filter_jobs(
                utils.get_active_jobs_from_api(self.client))
            try:
                utils.save_jobs_to_disk(
                    [job for job in job_doc_list
                     if self.owns_job(job['job_id'])], self.job_path)
            except Exception as e:
                LOG.error('Unable to save jobs to {0}. '
                          '{1}'.format(self.job_path, e))
            return job_doc_list
        else:
            return utils.get_jobs_from_disk(self.job_path)

    def start_session(self, session_id, job_id, session_tag):
        if self.client:
            return self.client.sessions.start_session(session_id,
                                                      job_id,
                                                      session_tag)
        else:
            raise Exception("Unable to start session: api not in use.")

    def end_session(self, session_id, job_id, session_tag, result):
        if self.client:
            return self.client.sessions.end_session(session_id,
                                                    job_id,
                                                    session_tag,
                                                    result)
        else:
            raise Exception("Unable to end session: api not in use.")

    def create_backup_record(self, metadata_doc, project_id=None,
                             user_credentials=None):
        """Create a backup record in freezer-api.

        :param metadata_doc: dict containing backup metadata
        :param project_id: optional project ID to scope the creation
        :param user_credentials: dict containing user credentials/trust_id
        :return: created backup_id string (or dict if API returns object)
        """
        client = self._get_client_for_user_credentials(user_credentials)
        if not client:
            return None
        # The backup metadata record is scoped by the auth token (the project
        # is encoded in the request URL /v2/{project_id}/backups), so there is
        # no need to pass project_id explicitly. The client never sent it, so
        # passing it was a no-op that raised a TypeError against the stock
        # client. Upload the metadata document as-is.
        res = client.backups.create(metadata_doc)
        LOG.info("Created backup record in freezer-api: %s", res)
        return res

    def delete_backup_record(self, backup_id, user_credentials=None):
        """Delete a backup record from freezer-api.

        :param backup_id: string ID of the backup record to delete
        :param user_credentials: dict containing user credentials/trust_id
        """
        client = self._get_client_for_user_credentials(user_credentials)
        if not client:
            return
        try:
            client.backups.delete(backup_id)
            LOG.info("Successfully deleted backup record %s from freezer-api",
                     backup_id)
        except Exception as e:
            LOG.warning("Failed to delete backup record %s: %s", backup_id, e)

    def upload_metadata(self, metadata_doc, project_id=None,
                        user_credentials=None):
        """Upload or update backup metadata in freezer-api."""
        client = self._get_client_for_user_credentials(user_credentials)
        if not client:
            return
        backup_id = metadata_doc.get('backup_id')
        if backup_id:
            try:
                client.backups.update(backup_id, metadata_doc)
                LOG.info(
                    "Successfully updated backup record %s in freezer-api",
                    backup_id
                )
                return
            except Exception as e:
                LOG.warning(
                    "Failed to update backup record %s in freezer-api: %s",
                    backup_id, e
                )
        # The backup metadata record is scoped by the auth token (the project
        # is encoded in the request URL /v2/{project_id}/backups), so there is
        # no need to pass project_id explicitly. The client never sent it, so
        # passing it was a no-op that raised a TypeError against the stock
        # client. Upload the metadata document as-is.
        client.backups.create(metadata_doc)

    def process_agent_result(self, result_doc, project_id=None,
                             user_credentials=None):
        """Process execution result payload returned by freezer-agent."""
        deleted_ids = result_doc.get(constants.DELETED_BACKUP_IDS, [])
        for del_id in deleted_ids:
            self.delete_backup_record(del_id,
                                      user_credentials=user_credentials)

        if 'backup_id' in result_doc or 'action' in result_doc:
            self.upload_metadata(result_doc, project_id=project_id,
                                 user_credentials=user_credentials)

    def start(self):
        if self.coordinator:
            try:
                self.coordinator.start()
            except Exception as e:
                LOG.warning('Coordination unavailable, jobs will be '
                            'skipped until it is restored: %s', e)
        utils.do_register(self.client)
        self.poll()
        self.scheduler.start()
        try:
            while True:
                # Due to the new Background scheduler nature, we need to keep
                # the main thread alive.
                time.sleep(1)
        except (KeyboardInterrupt, SystemExit):
            # Not strictly necessary if daemonic mode is enabled but
            # should be done if possible
            self.scheduler.shutdown(wait=False)
        finally:
            if self.coordinator:
                self.coordinator.stop()

    def update_job(self, job_id, job_doc, user_credentials=None):
        client = self._get_client_for_user_credentials(user_credentials)
        if not client:
            return
        try:
            return client.jobs.update(job_id, job_doc)
        except Exception as e:
            LOG.error("Job update error: {0}".format(e))

    def update_job_metadata(self, job_id, job_doc, user_credentials=None):
        """
        Pushes to the API the updates the job_schedule, session_id and
        session_tag information of the job_doc. This avoids sending
        job_actions and causing 409 conflicts.

        :param job_id: id of the job to modify
        :param job_doc: dict containing the job information
        :param user_credentials: dict containing user credentials
        :return: None
        """
        doc = {
            'job_schedule': job_doc.get('job_schedule', {}),
            'session_id': job_doc.get('session_id', ''),
            'session_tag': job_doc.get('session_tag', 0)
        }
        self.update_job(job_id, doc, user_credentials=user_credentials)

    def _get_client_for_user_credentials(self, user_credentials=None):
        if not user_credentials:
            return self.client

        os_trust_id = user_credentials.get('trust_id')
        if os_trust_id:
            try:
                opts = client_utils.Namespace({})
                opts.insecure = CONF.scheduler.insecure
                update_auth_options(CONF, opts)
                opts.os_trust_id = os_trust_id

                client_opts = client_utils.Namespace({'opts': opts})
                trust_client = client_utils.get_client_instance(
                    opts=client_opts, api_version='2')
                if CONF.scheduler.client_id:
                    trust_client.client_id = CONF.scheduler.client_id
                return trust_client
            except Exception as e:
                LOG.error(
                    "Failed to initialize client for trust %s: %s",
                    os_trust_id, e
                )
                return None
        return self.client

    def is_scheduled(self, job_id):
        return self.scheduler.get_job(job_id) is not None

    def create_job(self, job_doc):
        job = scheduler_job.Job.create(self, self.freezerc_executable, job_doc)
        self.jobs[job.id] = job
        LOG.info("Created job {0}".format(job.id))
        return job

    def poll(self):
        try:
            LOG.info("Polling for jobs from API")
            if self.coordinator:
                # One membership snapshot and one hash ring per tick.
                self.coordinator.refresh()
            work_job_doc_list = self.get_jobs()
        except Exception as e:
            LOG.error("Unable to get jobs: {0}".format(e))
            return

        work_job_id_list = []

        # create job if necessary, then let it process its events
        for job_doc in work_job_doc_list:
            job_id = job_doc['job_id']
            local_job: scheduler_job.Job | None = self.jobs.get(job_id)

            # In clustered mode only the owning member schedules and runs
            # a job — but a member still executing it keeps handling its
            # events (e.g. abort) until the run ends. Otherwise stop
            # scheduling it locally (no API write: the new owner now
            # manages its status).
            if not self.owns_job(job_id) and not (
                    local_job and local_job.is_running()):
                if local_job:
                    with self.lock:
                        self.jobs.pop(job_id, None)
                        local_job.unschedule()
                continue

            work_job_id_list.append(job_id)
            job = local_job or self.create_job(job_doc)

            # check for abort status
            if job_doc['job_schedule']['event'] == 'abort':
                # In clustered mode current_pid may belong to another
                # member's host; only the member running the job kills it.
                if not self.coordinator or job.is_running():
                    pid = int(job_doc['job_schedule']['current_pid'])
                    utils.terminate_subprocess(pid, 'freezer-agent')

            job.process_event(job_doc)

        # request removal of any job that has been removed in the api
        for job_id, job in self.jobs.items():
            if job_id not in work_job_id_list:
                job.remove()

        remove_list = [job_id for job_id, job in self.jobs.items()
                       if job.can_be_removed()]

        for k in remove_list:
            self.jobs.pop(k)

    def stop(self):
        sys.exit()

    def reload(self):
        LOG.warning("reload not supported")


def update_auth_options(conf, client_opts):
    """
    Map options from the service_auth group onto a flat Namespace for
    freezerclient. Values from [service_auth] in the config file are used;
    CLI/env-var values (already resolved by oslo_config onto CONF.service_auth)
    naturally take precedence because oslo_config resolves them first.
    """
    for opt in arguments.build_os_options():
        main_val = getattr(conf.service_auth, opt.dest, None)
        if main_val:
            setattr(client_opts, opt.dest, main_val)


def main():
    possible_actions = ['start', 'stop', 'restart', 'status', 'reload']

    arguments.parse_args(possible_actions)
    arguments.setup_logging()

    if CONF.action not in possible_actions:
        CONF.print_help()
        return 65  # os.EX_DATAERR

    apiclient = None
    if CONF.scheduler.no_api is False:
        try:
            opts = client_utils.Namespace({})
            opts.insecure = CONF.scheduler.insecure
            update_auth_options(CONF, opts)

            client_opts = client_utils.Namespace({'opts': opts})

            if CONF.scheduler.enable_v1_api:
                apiclient = client_utils.get_client_instance(opts=client_opts,
                                                             api_version='1')
            else:
                apiclient = client_utils.get_client_instance(opts=client_opts,
                                                             api_version='2')

            if CONF.scheduler.client_id:
                apiclient.client_id = CONF.scheduler.client_id
        except Exception as e:
            LOG.error(e)
            print(e)
            sys.exit(1)
    else:
        if winutils.is_windows():
            print("--no-api mode is not available on windows")
            return 69  # os.EX_UNAVAILABLE

    # Clustered mode is opt-in and only meaningful when talking to the API.
    # The coordinator is created here but connected later in start() so its
    # heartbeat thread is spawned after daemonization.
    coordinator = None
    if CONF.coordination.backend_url:
        if apiclient is None:
            LOG.warning('Coordination is configured but the scheduler runs '
                        'in --no-api mode; running standalone.')
        elif winutils.is_windows() and not CONF.scheduler.no_daemon:
            # The Windows service re-creates its own FreezerScheduler in
            # win_service and cannot carry the coordinator across.
            LOG.warning('Coordination is not supported in Windows service '
                        'mode; running standalone.')
        else:
            coordinator = scheduler_coordination.SchedulerCoordinator(
                client_id=apiclient.client_id,
                backend_url=CONF.coordination.backend_url)
            LOG.info('Scheduler coordination enabled for cluster %s',
                     apiclient.client_id)

    freezer_utils.create_dir(CONF.scheduler.jobs_dir, do_log=False)
    freezer_scheduler = FreezerScheduler(
        apiclient=apiclient,
        interval=int(CONF.scheduler.interval),
        job_path=CONF.scheduler.jobs_dir,
        concurrent_jobs=CONF.scheduler.concurrent_jobs,
        coordinator=coordinator
    )

    if CONF.scheduler.no_daemon:
        print('Freezer Scheduler running in no-daemon mode')
        LOG.debug('Freezer Scheduler running in no-daemon mode')
        if winutils.is_windows():
            daemon = win_daemon.NoDaemon(daemonizable=freezer_scheduler)
        else:
            daemon = linux_daemon.NoDaemon(daemonizable=freezer_scheduler)
    else:
        if winutils.is_windows():
            daemon = win_daemon.Daemon(
                daemonizable=freezer_scheduler,
                interval=int(CONF.scheduler.interval),
                job_path=CONF.scheduler.jobs_dir,
                insecure=CONF.scheduler.insecure,
                concurrent_jobs=CONF.scheduler.concurrent_jobs
            )
        else:
            daemon = linux_daemon.Daemon(daemonizable=freezer_scheduler)

    if CONF.action == 'start':
        daemon.start()
    elif CONF.action == 'stop':
        daemon.stop()
    elif CONF.action == 'restart':
        daemon.restart()
    elif CONF.action == 'reload':
        daemon.reload()
    elif CONF.action == 'status':
        daemon.status()

    # os.RETURN_CODES are only available to posix like systems, on windows
    # we need to translate the code to an actual number which is the equivalent
    return 0  # os.EX_OK


if __name__ == '__main__':
    sys.exit(main())
