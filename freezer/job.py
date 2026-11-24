# (c) Copyright 2014,2015 Hewlett-Packard Development Company, L.P.
# (C) Copyright 2016 Hewlett Packard Enterprise Development Company LP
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


import abc
from concurrent import futures
import datetime
import os
import sys
import time

from oslo_config import cfg
from oslo_log import log
from oslo_utils import importutils

from freezer.common import client_manager
from freezer.common import constants
from freezer.openstack import admin
from freezer.openstack import backup
from freezer.openstack import restore
from freezer.snapshot import snapshot
from freezer.utils import checksum
from freezer.utils import exec_cmd
from freezer.utils import utils

CONF = cfg.CONF
LOG = log.getLogger(__name__)


class Job(metaclass=abc.ABCMeta):
    """
    :type storage: freezer.storage.base.Storage
    :type engine: freezer.engine.engine.BackupEngine
    """

    def __init__(self, conf_dict, storage):
        self.conf = conf_dict
        self.storage = storage
        self.engine = conf_dict.engine
        self.backup_name = self.get_backup_name()
        self.container = self.get_container()
        self._general_validation()
        self._validate()
        self.client = client_manager.get_client_manager(CONF)
        self.nova = self.client.get_nova()
        self.cinder = self.client.get_cinder()
        self.glance = self.client.get_glance()
        if self.conf.nova_inst_name:
            self.nova_instance_ids = [server.id for server in
                                      self.nova.servers(details=False)
                                      if server.name ==
                                      self.conf.nova_inst_name]
        if self.conf.cinder_vol_name:
            self.cinder_vol_ids = [volume.id for volume in
                                   self.cinder.volumes()
                                   if volume.name ==
                                   self.conf.cinder_inst_name]

        if self.conf.glance_image_name:
            self.glance_image_ids = [image.id for image in
                                     self.glance.images()
                                     if image.name ==
                                     self.conf.glance_image_name]

        if self.conf.glance_image_name_filter:
            self.glance_image_ids = [image.id for image in
                                     self.glance.images()
                                     if self.conf.glance_image_name_filter
                                     not in image.name]

    def get_backup_name(self):
        template = getattr(self.conf, 'backup_name', None)
        if not template:
            template = "freezer_{mode}_{resource_id}"

        mode = getattr(self.conf, 'mode', '')
        if mode in ('cindernative', 'cinder'):
            resource_id = (getattr(self.conf, 'cindernative_vol_id', None) or
                           getattr(self.conf, 'cinder_vol_id', None) or
                           '')
        elif mode == 'nova':
            resource_id = getattr(self.conf, 'nova_inst_id', None) or ''
        elif mode == 'glance':
            resource_id = getattr(self.conf, 'glance_image_id', None) or ''
        else:
            resource_id = getattr(self.conf, 'hostname', '') or ''

        try:
            return template.format(
                mode=mode,
                backup_media=getattr(self.conf, 'backup_media', '') or '',
                storage=getattr(self.conf, 'storage', '') or '',
                container=getattr(self.conf, 'container', '') or '',
                project_id=getattr(self.conf, 'project_id', '') or '',
                resource_id=resource_id,
            )
        except (KeyError, ValueError, IndexError) as e:
            LOG.warning("Failed to format backup name template '{0}': {1}. "
                        "Returning template as-is.".format(template, e))
            return template

    def get_container(self):
        if getattr(self.conf, 'mode', None) == 'cindernative':
            return self.get_cindernative_container()
        return getattr(self.conf, 'container', '')

    @abc.abstractmethod
    def _validate(self):
        """
        Method that validates if all arguments available to execute the job
        or not
        :return: True or raise an error
        """
        pass

    def _general_validation(self):
        """
        Apply general validation rules.
        :return: True or raise an error
        """
        LOG.info("Validating args for the {0} job.".format(self.conf.action))
        if not self.conf.action:
            raise ValueError("Please provide a valid action with --action")

        if self.conf.action in ('backup', 'restore', 'admin') \
                and self.conf.backup_media == 'fs' \
                and not self.backup_name:
            raise ValueError('A value for --backup-name is required')

    def get_cindernative_container(self):
        container_template = getattr(self.conf,
                                     'cindernative_backup_container', '')
        if not container_template:
            return ''
        try:
            return container_template.format(
                project_id=getattr(self.conf, 'project_id', ''),
                volume_id=getattr(self.conf, 'cindernative_vol_id', ''),
                backup_name=self.backup_name
            )
        except (KeyError, ValueError, IndexError):
            return container_template

    @abc.abstractmethod
    def execute(self):
        pass


class InfoJob(Job):

    def _validate(self):
        # no validation required for this job
        pass

    def execute(self):
        info = self.storage.info()
        if not info:
            return
        fields = ["Container", "Size", "Object Count"]
        data = []
        for container in info:
            if self.container:
                container_name = container.get('container_name')
                if container_name != self.container:
                    continue

            values = [
                container.get('container_name'),
                container.get('size'),
                container.get('objects_count')
            ]
            data.append(values)

            if self.container:
                break  # values for given container were found
        return [fields, data]


class BackupJob(Job):

    def _validate(self):
        if self.conf.mode == 'fs':
            if not self.conf.path_to_backup:
                raise ValueError('path-to-backup argument must be provided')
            if not self.conf.incremental and (self.conf.max_level or
                                              self.conf.always_level):
                raise Exception(
                    'backup-level options require the incremental option')
        elif self.conf.mode == 'nova':
            if self.conf.incremental:
                raise ValueError("Incremental nova backup is not supported")

            if not self.conf.nova_inst_id and not self.conf.project_id \
                    and not self.conf.nova_inst_name:
                raise ValueError("nova-inst-id or project-id or nova-inst-name"
                                 " argument must be provided")
        elif self.conf.mode == 'glance':
            if self.conf.incremental:
                raise ValueError("Incremental glance backup is not supported")

            if not self.conf.glance_image_id and not self.conf.project_id \
                    and not self.conf.glance_image_name \
                    and not self.conf.glance_image_name_filter:
                raise ValueError("glance-image-id or project-id or"
                                 " glance-image-name or "
                                 " glance-image-name_filter "
                                 "argument must be provided")

        elif self.conf.mode == 'cinder':
            if not self.conf.cinder_vol_id and not self.conf.cinder_vol_name:
                raise ValueError("cinder-vol-id or cinder-vol-name argument "
                                 "must be provided")

        elif self.conf.mode == "cindernative":
            if not self.conf.cindernative_vol_id:
                raise ValueError("cindernative-vol-id"
                                 " argument must be provided")
            if '/' in self.container:
                raise ValueError("in cindernative mode, container name must "
                                 "not contain any slash characters, i.e, no "
                                 "subdirectory structure")
        else:
            pass

    def execute(self):
        LOG.info('Backup job started. '
                 'backup_name: {0}, container: {1}, hostname: {2}, mode: {3},'
                 ' Storage: {4}, compression: {5}'
                 .format(self.backup_name, self.container,
                         self.conf.hostname, self.conf.mode, self.conf.storage,
                         self.conf.compression))
        try:
            if self.conf.mode == 'fs' and self.conf.sync:
                LOG.info('Executing sync to flush the file system buffer.')
                (out, err) = utils.create_subprocess('sync')
                if err:
                    LOG.error('Error while sync exec: {0}'.format(err))
        except Exception as error:
            LOG.error('Error while sync exec: {0}'.format(error))

        mod_name = 'freezer.mode.{0}.{1}'.format(
            self.conf.mode, self.conf.mode.capitalize() + 'Mode')
        app_mode = importutils.import_object(mod_name, self.conf)
        backup_level = self.backup(app_mode)
        level = backup_level or 0

        metadata = {
            'curr_backup_level': level,
            'fs_real_path': self.conf.path_to_backup,
            'vol_snap_path': self.conf.path_to_backup,
            'client_os': sys.platform,
            'client_version': self.conf.__version__,
            'time_stamp': self.conf.time_stamp,
        }
        fields = ['action',
                  'always_level',
                  'backup_media',
                  'backup_name',
                  'container',
                  'container_segments',
                  'dry_run',
                  'hostname',
                  'path_to_backup',
                  'max_level',
                  'time_stamp',
                  'log_file',
                  'storage',
                  'mode',
                  'proxy',
                  'compression',
                  'ssh_key',
                  'ssh_username',
                  'ssh_host',
                  'ssh_port',
                  'consistency_checksum',
                  'cindernative_backup_az',
                  'cindernative_backup_container',
                  'cindernative_vol_id',
                  # Source resource identifiers, so a backup record is
                  # self-describing and can be located for restore via the
                  # API. Only stable IDs are stored (not the mutable *_name
                  # fields, which can change and are not used to locate the
                  # backup).
                  'nova_inst_id',
                  'cinder_vol_id',
                  'cinderbrick_vol_id',
                  'glance_image_id',
                  'engine_name',
                  ]
        for field_name in fields:
            metadata[field_name] = self.conf.__dict__.get(field_name, '') or ''
        if getattr(self.conf, 'backup_id', None):
            metadata['backup_id'] = self.conf.backup_id
        if getattr(self.conf, 'cinder_backup_id', None):
            metadata['cinder_backup_id'] = self.conf.cinder_backup_id
        if getattr(self.conf, 'status', None):
            metadata['status'] = self.conf.status
        metadata['backup_name'] = self.backup_name
        metadata['container'] = self.container
        return metadata

    def backup(self, app_mode):
        """

        :type app_mode: freezer.mode.mode.Mode
        :return:
        """
        backup_media = self.conf.backup_media

        time_stamp = utils.DateTime.now().timestamp
        self.conf.time_stamp = time_stamp

        if backup_media == 'fs':
            LOG.info('Path to backup: {0}'.format(self.conf.path_to_backup))
            app_mode.prepare()
            snapshot_taken = snapshot.snapshot_create(self.conf)
            if snapshot_taken:
                app_mode.release()
            try:
                filepath = '.'
                chdir_path = os.path.expanduser(
                    os.path.normpath(self.conf.path_to_backup.strip()))
                if not os.path.exists(chdir_path):
                    msg = 'Path to backup does not exist {0}'.format(
                        chdir_path)
                    LOG.critical(msg)
                    raise IOError(msg)
                if not os.path.isdir(chdir_path):
                    filepath = os.path.basename(chdir_path)
                    chdir_path = os.path.dirname(chdir_path)
                os.chdir(chdir_path)

                # Checksum for Backup Consistency
                if self.conf.consistency_check:
                    ignorelinks = (self.conf.dereference_symlink is None or
                                   self.conf.dereference_symlink == 'hard')
                    consistency_checksum = checksum.CheckSum(
                        filepath, ignorelinks=ignorelinks).compute()
                    LOG.info('Computed checksum for consistency {0}'.
                             format(consistency_checksum))
                    self.conf.consistency_checksum = consistency_checksum

                return self.engine.backup(
                    backup_resource=filepath,
                    hostname_backup_name=self.conf.hostname_backup_name,
                    incremental=self.conf.incremental,
                    max_level=self.conf.max_level,
                    always_level=self.conf.always_level,
                    restart_always_level=self.conf.restart_always_level)

            finally:
                # whether an error occurred or not, remove the snapshot anyway
                app_mode.release()
                if snapshot_taken:
                    snapshot.snapshot_remove(
                        self.conf, self.conf.shadow,
                        self.conf.windows_volume)

        elif backup_media == 'nova':
            if self.conf.project_id:
                return self.engine.backup_nova_tenant(
                    project_id=self.conf.project_id,
                    hostname_backup_name=self.conf.hostname_backup_name,
                    incremental=self.conf.incremental,
                    max_level=self.conf.max_level,
                    always_level=self.conf.always_level,
                    restart_always_level=self.conf.restart_always_level)

            elif self.conf.nova_inst_id:
                LOG.info('Executing nova backup. Instance ID: {0}'.format(
                    self.conf.nova_inst_id))

                hostname_backup_name = os.path.join(
                    self.conf.hostname_backup_name,
                    self.conf.nova_inst_id)
                return self.engine.backup(
                    backup_resource=self.conf.nova_inst_id,
                    hostname_backup_name=hostname_backup_name,
                    incremental=self.conf.incremental,
                    max_level=self.conf.max_level,
                    always_level=self.conf.always_level,
                    restart_always_level=self.conf.restart_always_level)

            else:
                executor = futures.ThreadPoolExecutor(
                    max_workers=len(self.nova_instance_ids))
                futures_list = []
                for instance_id in self.nova_instance_ids:
                    hostname_backup_name = os.path.join(
                        self.conf.hostname_backup_name, instance_id)
                    futures_list.append(executor.submit(
                        self.engine.backup(
                            backup_resource=instance_id,
                            hostname_backup_name=hostname_backup_name,
                            incremental=self.conf.incremental,
                            max_level=self.conf.max_level,
                            always_level=self.conf.always_level,
                            restart_always_level=self.conf.restart_always_level
                        )))

                futures.wait(futures_list, CONF.timeout)

        elif backup_media == 'glance':
            if self.conf.project_id:
                return self.engine.backup_glance_tenant(
                    project_id=self.conf.project_id,
                    hostname_backup_name=self.conf.hostname_backup_name,
                    incremental=self.conf.incremental,
                    max_level=self.conf.max_level,
                    always_level=self.conf.always_level,
                    restart_always_level=self.conf.restart_always_level)

            elif self.conf.glance_image_id:
                LOG.info('Executing glance backup. Image ID: {0}'.format(
                    self.conf.glance_image_id))

                hostname_backup_name = os.path.join(
                    self.conf.hostname_backup_name,
                    self.conf.glance_image_id)
                return self.engine.backup(
                    backup_resource=self.conf.glance_image_id,
                    hostname_backup_name=hostname_backup_name,
                    incremental=self.conf.incremental,
                    max_level=self.conf.max_level,
                    always_level=self.conf.always_level,
                    restart_always_level=self.conf.restart_always_level)

            else:
                executor = futures.ThreadPoolExecutor(
                    max_workers=len(self.glance_image_ids))
                futures_list = []
                for image_id in self.glance_image_ids:
                    hostname_backup_name = os.path.join(
                        self.conf.hostname_backup_name, image_id)
                    futures_list.append(executor.submit(
                        self.engine.backup(
                            backup_resource=image_id,
                            hostname_backup_name=hostname_backup_name,
                            incremental=self.conf.incremental,
                            max_level=self.conf.max_level,
                            always_level=self.conf.always_level,
                            restart_always_level=self.conf.restart_always_level
                        )))

                futures.wait(futures_list, CONF.timeout)

        elif backup_media == 'cindernative':
            LOG.info('Executing cinder native backup. Volume ID: {0}, '
                     'incremental: {1}, container: {2}'.format(
                         self.conf.cindernative_vol_id,
                         self.conf.incremental,
                         self.container))

            backup_os = backup.BackupOs(self.conf.client_manager,
                                        self.container,
                                        self.storage,
                                        self.conf.temp_resource_prefix)
            metadata = {
                'created_by': 'freezer',
            }
            if getattr(self.conf, 'backup_id', None):
                metadata['freezer_backup_id'] = self.conf.backup_id

            cinder_backup = backup_os.backup_cinder(
                self.conf.cindernative_vol_id,
                name=self.backup_name,
                incremental=self.conf.incremental,
                availability_zone=self.conf.cindernative_backup_az,
                description="Backup created by Freezer for volume {0}".format(
                    self.conf.cindernative_vol_id),
                metadata=metadata)
            self.conf.cinder_backup_id = getattr(cinder_backup, 'id', None)
            # Cinder native backups are handled asynchronously by the Cinder
            # service without returning multi-level backup numbers to Freezer.
            # We return level 0 as the default curr_backup_level.
            # TODO(noonedeadpunk): Periodically poll/wait for Cinder backup
            # so we can verify the actual status before updating freezer-api
            # records to 'available', rather than assuming immediate success.
            self.conf.status = constants.BackupStatus.AVAILABLE
            return 0
        elif backup_media == 'cinder':
            backup_os = backup.BackupOs(self.conf.client_manager,
                                        self.container,
                                        self.storage,
                                        self.conf.temp_resource_prefix)
            freezer_backup_id = getattr(self.conf, 'backup_id', None)
            if self.conf.cinder_vol_id:
                LOG.info('Executing cinder snapshot. Volume ID: {0}'.format(
                         self.conf.cinder_vol_id))
                backup_os.backup_cinder_by_glance(self.conf.cinder_vol_id,
                                                  freezer_backup_id)
            else:
                executor = futures.ThreadPoolExecutor(
                    max_workers=len(self.cinder_vol_ids))
                futures_list = []
                for instance_id in self.cinder_vol_ids:
                    LOG.info('Executing cinder snapshot. Volume ID:'
                             ' {0}'.format(instance_id))
                    futures_list.append(executor.submit(
                        backup_os.backup_cinder_by_glance(instance_id,
                                                          freezer_backup_id)))

                futures.wait(futures_list, CONF.timeout)
            if freezer_backup_id:
                # The record freezer-scheduler created before the backup
                # says it is being created.
                self.conf.status = constants.BackupStatus.AVAILABLE

        elif backup_media == 'cinderbrick':
            LOG.info('Executing cinder volume backup using os-brick. '
                     'Volume ID: {0}'.format(self.conf.cinderbrick_vol_id))
            return self.engine.backup(
                backup_resource=self.conf.cinderbrick_vol_id,
                hostname_backup_name=self.conf.hostname_backup_name,
                incremental=self.conf.incremental,
                max_level=self.conf.max_level,
                always_level=self.conf.always_level,
                restart_always_level=self.conf.restart_always_level)
        else:
            raise Exception('unknown parameter backup_media %s' % backup_media)
        return None


class RestoreJob(Job):

    def _validate(self):
        if not any([self.conf.restore_abs_path,
                    self.conf.nova_inst_id,
                    self.conf.nova_inst_name,
                    self.conf.glance_image_id,
                    self.conf.cinder_vol_id,
                    self.conf.cinder_vol_name,
                    self.conf.cindernative_vol_id,
                    self.conf.cinderbrick_vol_id,
                    self.conf.glance_image_name,
                    self.conf.glance_image_name_filter,
                    self.conf.project_id]):
            raise ValueError("--restore-abs-path is required")
        if (self.conf.backup_media != 'cindernative' and
                not self.container):
            raise ValueError("--container is required")
        if not self.conf.incremental and (self.conf.max_level or
                                          self.conf.always_level):
            raise Exception(
                'incremental option is required for backup level options')

    def execute(self):
        conf = self.conf
        LOG.info('Executing Restore...')
        restore_timestamp = None

        restore_abs_path = conf.restore_abs_path
        if conf.restore_from_date:
            restore_timestamp = utils.date_to_timestamp(conf.restore_from_date)
        if conf.backup_media == 'fs':
            self.engine.restore(
                hostname_backup_name=self.conf.hostname_backup_name,
                restore_resource=restore_abs_path,
                overwrite=conf.overwrite,
                recent_to_date=restore_timestamp,
                backup_media=conf.mode)

            try:
                if conf.consistency_checksum:
                    backup_checksum = conf.consistency_checksum
                    restore_checksum = checksum.CheckSum(restore_abs_path,
                                                         ignorelinks=True)
                    if restore_checksum.compare(backup_checksum):
                        LOG.info('Consistency check success.')
                    else:
                        raise ConsistencyCheckException(
                            "Backup Consistency Check failed: backup checksum "
                            "({0}) and restore checksum ({1}) did not match.".
                            format(backup_checksum, restore_checksum.checksum))
            except OSError as e:
                raise ConsistencyCheckException(
                    "Backup Consistency Check failed: could not checksum file"
                    " {0} ({1})".format(e.filename, e.strerror))
            return {}

        elif conf.backup_media == 'nova':
            if self.conf.project_id:
                return self.engine.restore_nova_tenant(
                    project_id=self.conf.project_id,
                    hostname_backup_name=self.conf.hostname_backup_name,
                    overwrite=conf.overwrite,
                    recent_to_date=restore_timestamp)

            elif conf.nova_inst_id:
                LOG.info("Restoring nova backup. Instance ID: {0}, "
                         "timestamp: {1} network-id {2}".format(
                             conf.nova_inst_id,
                             restore_timestamp,
                             conf.nova_restore_network))
                hostname_backup_name = os.path.join(
                    self.conf.hostname_backup_name,
                    self.conf.nova_inst_id)
                self.engine.restore(
                    hostname_backup_name=hostname_backup_name,
                    restore_resource=conf.nova_inst_id,
                    overwrite=conf.overwrite,
                    recent_to_date=restore_timestamp,
                    backup_media=conf.mode)

            else:
                for instance_id in self.nova_instance_ids:
                    LOG.info("Restoring nova backup. Instance ID: {0}, "
                             "timestamp: {1} network-id {2}".format(
                                 instance_id, restore_timestamp,
                                 conf.nova_restore_network))
                    hostname_backup_name = os.path.join(
                        self.conf.hostname_backup_name, instance_id)
                    self.engine.restore(
                        hostname_backup_name=hostname_backup_name,
                        restore_resource=instance_id,
                        overwrite=conf.overwrite,
                        recent_to_date=restore_timestamp,
                        backup_media=conf.mode)

        elif conf.backup_media == 'glance':
            if self.conf.project_id:
                return self.engine.restore_glance_tenant(
                    project_id=self.conf.project_id,
                    hostname_backup_name=self.conf.hostname_backup_name,
                    overwrite=conf.overwrite,
                    recent_to_date=restore_timestamp)

            elif conf.glance_image_id:
                LOG.info("Restoring glance backup. Image ID: {0}, "
                         "timestamp: {1} ".format(conf.glance_image_id,
                                                  restore_timestamp))
                hostname_backup_name = os.path.join(
                    self.conf.hostname_backup_name,
                    self.conf.glance_image_id)
                self.engine.restore(
                    hostname_backup_name=hostname_backup_name,
                    restore_resource=conf.glance_image_id,
                    overwrite=conf.overwrite,
                    recent_to_date=restore_timestamp,
                    backup_media=conf.mode)

            else:
                for image_id in self.glance_image_ids:
                    LOG.info("Restoring glance backup. Image ID: {0}, "
                             "timestamp: {1}".format(image_id,
                                                     restore_timestamp))
                    hostname_backup_name = os.path.join(
                        self.conf.hostname_backup_name, image_id)
                    self.engine.restore(
                        hostname_backup_name=hostname_backup_name,
                        restore_resource=image_id,
                        overwrite=conf.overwrite,
                        recent_to_date=restore_timestamp,
                        backup_media=conf.mode)

        elif conf.backup_media == 'cinder':
            res = restore.RestoreOs(conf.client_manager, self.container,
                                    self.storage, conf.temp_resource_prefix)
            if conf.cinder_vol_id:
                LOG.info("Restoring cinder backup from glance. "
                         "Volume ID: {0}, timestamp: {1}".format(
                             conf.cinder_vol_id,
                             restore_timestamp))
                res.restore_cinder_by_glance(conf.cinder_vol_id,
                                             restore_timestamp)
            else:
                for instance_id in self.cinder_vol_ids:
                    LOG.info("Restoring cinder backup from glance. "
                             "Volume ID: {0}, timestamp: {1}".format(
                                 instance_id, restore_timestamp))
                    res.restore_cinder_by_glance(instance_id,
                                                 restore_timestamp)
        elif conf.backup_media == 'cindernative':
            res = restore.RestoreOs(conf.client_manager)
            LOG.info("Restoring cinder native backup. Volume ID {0}, Backup ID"
                     " {1}, timestamp: {2}".format(conf.cindernative_vol_id,
                                                   conf.cindernative_backup_id,
                                                   restore_timestamp))
            res.restore_cinder(conf.cindernative_vol_id,
                               conf.cindernative_backup_id,
                               restore_timestamp)
        elif conf.backup_media == 'cinderbrick':
            LOG.info("Restoring cinder backup using os-brick. Volume ID {0}, "
                     "timestamp: {1}".format(conf.cinderbrick_vol_id,
                                             restore_timestamp))
            self.engine.restore(
                hostname_backup_name=self.conf.hostname_backup_name,
                restore_resource=conf.cinderbrick_vol_id,
                overwrite=conf.overwrite,
                recent_to_date=restore_timestamp,
                backup_media=conf.mode)
        else:
            raise Exception("unknown backup type: %s" % conf.backup_media)
        return {}


class AdminJob(Job):

    def __init__(self, conf_dict, storage):
        self.remove_timestamp = None
        super(AdminJob, self).__init__(conf_dict, storage)

    def _get_remove_timestamp(self):
        """Compute the removal cutoff timestamp or raise ValueError.

        Runs during validation so what gets executed is exactly what was
        checked.
        """
        if self.conf.remove_before_date is not None:
            return utils.date_to_timestamp(self.conf.remove_before_date)
        if self.conf.remove_from_date is not None:
            return utils.date_to_timestamp(self.conf.remove_from_date)
        try:
            if isinstance(self.conf.remove_older_than, bool):
                raise ValueError("--remove-older-than must be a number "
                                 "of days")
            days = float(self.conf.remove_older_than)
        except (TypeError, ValueError):
            raise ValueError("--remove-older-than must be a number of days")
        if not (days >= 0):
            raise ValueError("--remove-older-than must be a non-negative "
                             "number of days")
        try:
            timestamp = datetime.datetime.now() - \
                datetime.timedelta(days=days)
            return int(time.mktime(timestamp.timetuple()))
        except (OverflowError, ValueError):
            raise ValueError("--remove-older-than is too large to compute "
                             "a valid timestamp")

    def _validate(self):
        removal_options = {'--remove-before-date':
                           self.conf.remove_before_date,
                           '--remove-from-date':
                           self.conf.remove_from_date,
                           '--remove-older-than':
                           self.conf.remove_older_than}
        given = [name for name, value in removal_options.items()
                 if value is not None]
        if len(given) > 1:
            raise ValueError("Specify only one of %s"
                             % ", ".join(given))
        if self.conf.backup_media == 'cindernative':
            if not getattr(self.conf, 'cindernative_vol_id', None):
                raise ValueError("The parameter --cindernative-vol-id "
                                 "is required")
            if given:
                self.remove_timestamp = self._get_remove_timestamp()
            else:
                if isinstance(self.conf.fullbackup_rotation, bool):
                    raise ValueError(
                        "--fullbackup-rotation must be a positive integer"
                    )
                try:
                    rotation = int(self.conf.fullbackup_rotation)
                except (TypeError, ValueError):
                    raise ValueError(
                        "--fullbackup-rotation must be a positive integer"
                    )
                if rotation <= 0:
                    raise ValueError(
                        "--fullbackup-rotation must be a positive integer"
                    )
        else:
            if not given:
                raise ValueError("Specify removal date via "
                                 "--remove-before-date, --remove-from-date, "
                                 "or --remove-older-than")
            self.remove_timestamp = self._get_remove_timestamp()

    def execute(self):
        # remove backups by freezer admin action
        backup_media = self.conf.backup_media
        if backup_media == 'cindernative':
            admin_os = admin.AdminOs(self.conf.client_manager)
            freezer_only = getattr(self.conf, 'cindernative_freezer_only',
                                   True)
            if self.remove_timestamp is not None:
                deleted_ids = admin_os.remove_cinderbackup_older_than(
                    self.conf.cindernative_vol_id,
                    self.remove_timestamp,
                    freezer_only=freezer_only)
            else:
                deleted_ids = admin_os.del_off_limit_fullbackup(
                    self.conf.cindernative_vol_id,
                    self.conf.fullbackup_rotation,
                    freezer_only=freezer_only)
            return {constants.DELETED_BACKUP_IDS: deleted_ids}
        timestamp = self.remove_timestamp

        if self.conf.backup_media == 'cinder':
            if self.conf.cinder_vol_id:
                cinder_vol_ids = [self.conf.cinder_vol_id]
            else:
                cinder_vol_ids = self.cinder_vol_ids
            # The backups of the volumes of a backup, and of the retries
            # of one, share its record.
            deleted_ids = set()
            for cinder_vol_id in cinder_vol_ids:
                old_backups = self.get_cinder_old_backups(
                    timestamp,
                    cinder_vol_id
                )
                deleted_ids.update(self.remove_backup_dirs(old_backups,
                                                           cinder_vol_id))
            return {constants.DELETED_BACKUP_IDS: list(deleted_ids)}
        hostname_backup_name_set = set()

        if self.conf.backup_media == 'nova':
            if self.conf.project_id:
                instance_ids = self.engine.get_nova_tenant(
                    self.conf.project_id)
                for instance_id in instance_ids:
                    hostname_backup_name = os.path.join(
                        self.conf.hostname_backup_name, instance_id)
                    hostname_backup_name_set.add(hostname_backup_name)

            elif self.conf.nova_inst_id:
                hostname_backup_name = os.path.join(
                    self.conf.hostname_backup_name,
                    self.conf.nova_inst_id)
                hostname_backup_name_set.add(hostname_backup_name)

            else:
                for instance_id in self.nova_instance_ids:
                    hostname_backup_name = os.path.join(
                        self.conf.hostname_backup_name,
                        instance_id)
                    hostname_backup_name_set.add(hostname_backup_name)
        else:
            hostname_backup_name_set.add(self.conf.hostname_backup_name)

        for backup_name in hostname_backup_name_set:
            self.storage.remove_older_than(self.engine,
                                           timestamp,
                                           backup_name)
        return {}

    def get_cinder_old_backups(self, timestamp, cinder_vol_id):
        path_to_list = self.get_path_prefix(cinder_vol_id)

        old_backups = []
        backup_dirs = self.storage.listdir(path_to_list)
        for backup_dir in backup_dirs:
            if int(backup_dir) <= int(timestamp):
                old_backups.append(backup_dir)

        return old_backups

    def remove_backup_dirs(self, backups_to_remove, cinder_vol_id):
        """
        :return: ids of the freezer-api records of the removed backups
        """
        path_prefix = self.get_path_prefix(cinder_vol_id)
        deleted_ids = []
        for backup_to_remove in backups_to_remove:
            freezer_backup_id = self.get_cinder_freezer_backup_id(
                cinder_vol_id, backup_to_remove)
            path_to_remove = "{0}/{1}".format(path_prefix, backup_to_remove)
            LOG.info("Remove backup: {0}".format(path_to_remove))
            self.storage.rmtree(path_to_remove)
            if freezer_backup_id:
                deleted_ids.append(freezer_backup_id)
        return deleted_ids

    def get_cinder_freezer_backup_id(self, cinder_vol_id, backup_dir):
        """The id of the freezer-api record of a cinder backup.

        None for the backups made without one, or before it was recorded.
        """
        try:
            headers = self.storage.get_stream_headers(
                "{0}/{1}".format(cinder_vol_id, backup_dir))
        except Exception as e:
            LOG.warning("Could not read the headers of backup {0} of volume "
                        "{1}: {2}".format(backup_dir, cinder_vol_id, e))
            return None
        return (headers or {}).get(backup.FREEZER_BACKUP_ID_HEADER)

    def get_path_prefix(self, cinder_vol_id):
        if self.storage.type == 'swift':
            path_prefix = "{0}/{1}/{2}".format(
                self.storage.container,
                self.storage.segments,
                cinder_vol_id
            )
        elif self.storage.type in \
                ['local', 'ssh', 's3', 'ftp', 'ftps']:
            path_prefix = "{0}/{1}".format(
                self.storage.storage_path,
                cinder_vol_id
            )
        else:
            path_prefix = ''
        return path_prefix


class ExecJob(Job):

    def _validate(self):
        if not self.conf.command:
            raise ValueError("--command option is required")

    def execute(self):
        if self.conf.command:
            LOG.info('Executing exec job. Command: {0}'
                     .format(self.conf.command))
            exec_cmd.execute(self.conf.command)
        else:
            LOG.warning(
                'No command info options were set. Exiting.')
        return {}


class ConsistencyCheckException(Exception):
    pass
