# (c) Copyright 2014,2015 Hewlett-Packard Development Company, L.P.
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


"""
Freezer main.py related tests
"""

import os
import shutil
import tempfile
from unittest import mock
from unittest.mock import patch

from freezer.common import config
from freezer import job as jobs
from freezer.openstack import backup
from freezer.storage import local
from freezer.tests import commons
from freezer.utils import utils


class TestJob(commons.FreezerBaseTestCase):
    def setUp(self):
        super(TestJob, self).setUp()

    def test_execute(self):
        opt = commons.BackupOpt1()
        with mock.patch('openstack.connection.Connection'):
            job = jobs.InfoJob(opt, opt.storage)
        assert job.execute() is not None


class TestInfoJob(TestJob):

    def test_execute_nothing_to_do(self):
        backup_opt = commons.BackupOpt1()
        with mock.patch('openstack.connection.Connection'):
            job = jobs.InfoJob(backup_opt, backup_opt.storage)
        job.execute()

    def test_execute_list_containers(self):
        backup_opt = commons.BackupOpt1()
        with mock.patch('openstack.connection.Connection'):
            job = jobs.InfoJob(backup_opt, backup_opt.storage)
        job.execute()


class TestBackupJob(TestJob):
    def setUp(self):
        super(TestBackupJob, self).setUp()

    def test_execute_backup_fs_no_incremental_and_backup_level_raise(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'default'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None
        with mock.patch('openstack.connection.Connection'):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
        self.assertRaises(Exception, job.execute)  # noqa

    @mock.patch('freezer.openstack.backup.BackupOs')
    def test_execute_cindernative(self, mock_backup_os):
        fake_cinder = commons.FakeIdObject('cinder_backup_123')
        mock_backup_os.return_value.backup_cinder.return_value = fake_cinder

        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'cindernative'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'test_volume_id'
        backup_opt.cindernative_backup_az = 'test_az'
        backup_opt.backup_name = 'test_backup_name'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None
        backup_opt.backup_id = 'freezer_backup_uuid_123'

        with mock.patch('openstack.connection.Connection'):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        mock_backup_os.assert_called_once_with(
            backup_opt.client_manager,
            'test-container',
            backup_opt.storage,
            backup_opt.temp_resource_prefix
        )
        mock_backup_os.return_value.backup_cinder.assert_called_once_with(
            'test_volume_id',
            name='test_backup_name',
            incremental=False,
            availability_zone='test_az',
            description="Backup created by Freezer for volume test_volume_id",
            metadata={'created_by': 'freezer',
                      'freezer_backup_id': 'freezer_backup_uuid_123'}
        )
        self.assertEqual('test_az', metadata.get('cindernative_backup_az'))
        self.assertEqual(0, metadata.get('curr_backup_level'))
        self.assertIsInstance(metadata.get('curr_backup_level'), int)
        self.assertEqual('freezer_backup_uuid_123', metadata.get('backup_id'))
        self.assertEqual('cinder_backup_123', metadata.get('cinder_backup_id'))
        self.assertEqual('available', metadata.get('status'))

    def test_execute_fs_metadata_no_extra_cinder_ids(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'fs'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'fs'
        backup_opt.path_to_backup = '/tmp'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'), \
                mock.patch.object(jobs.BackupJob, 'backup', return_value=0):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        self.assertEqual(0, metadata.get('curr_backup_level'))
        self.assertNotIn('backup_id', metadata)
        self.assertNotIn('cinder_backup_id', metadata)

    def test_execute_nova_metadata_includes_resource_ids(self):
        """Backup metadata for nova mode must record nova_inst_id and
        engine_name so the backup record is self-describing and can be
        located for restore via the API without walking Swift paths.
        """
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'nova'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'nova'
        backup_opt.nova_inst_id = 'test-nova-inst-uuid'
        backup_opt.engine_name = 'nova'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'), \
                mock.patch.object(jobs.BackupJob, 'backup', return_value=0):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        self.assertEqual('test-nova-inst-uuid', metadata.get('nova_inst_id'))
        self.assertEqual('nova', metadata.get('engine_name'))
        self.assertEqual('nova', metadata.get('mode'))
        # Only stable IDs are stored; the mutable instance name is not.
        self.assertNotIn('nova_inst_name', metadata)

    def test_execute_cinder_metadata_includes_vol_id(self):
        """Backup metadata for cinder mode must record cinder_vol_id so
        the backup record is self-describing and can be located for restore.
        """
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'cinder'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'cinder'
        backup_opt.cinder_vol_id = 'test-cinder-vol-uuid'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'), \
                mock.patch.object(jobs.BackupJob, 'backup', return_value=0):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        self.assertEqual('test-cinder-vol-uuid', metadata.get('cinder_vol_id'))
        self.assertEqual('cinder', metadata.get('mode'))

    def _execute_cinder(self, mock_backup_os, backup_id):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'cinder'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'cinder'
        backup_opt.cinder_vol_id = 'vol1'
        backup_opt.backup_id = backup_id
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None
        with mock.patch('openstack.connection.Connection'):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            return job.execute()

    @mock.patch('freezer.openstack.backup.BackupOs')
    def test_execute_cinder_records_backup_id(self, mock_backup_os):
        metadata = self._execute_cinder(mock_backup_os, 'b1')
        mock_backup_os.return_value.backup_cinder_by_glance.\
            assert_called_once_with('vol1', 'b1')
        self.assertEqual('b1', metadata.get('backup_id'))
        # The record freezer-scheduler created says 'creating'.
        self.assertEqual('available', metadata.get('status'))

    @mock.patch('freezer.openstack.backup.BackupOs')
    def test_execute_cinder_without_backup_id(self, mock_backup_os):
        metadata = self._execute_cinder(mock_backup_os, None)
        mock_backup_os.return_value.backup_cinder_by_glance.\
            assert_called_once_with('vol1', None)
        self.assertNotIn('backup_id', metadata)
        self.assertNotIn('status', metadata)

    def test_execute_glance_metadata_includes_image_id(self):
        """Backup metadata for glance mode must record glance_image_id so
        the backup record is self-describing and can be located for restore.
        """
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'glance'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'glance'
        backup_opt.glance_image_id = 'test-glance-image-uuid'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'), \
                mock.patch.object(jobs.BackupJob, 'backup', return_value=0):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        self.assertEqual('test-glance-image-uuid',
                         metadata.get('glance_image_id'))
        self.assertEqual('glance', metadata.get('mode'))

    @mock.patch('freezer.openstack.backup.BackupOs')
    def test_execute_cindernative_without_az(self, mock_backup_os):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'cindernative'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'test_volume_id'
        backup_opt.backup_name = 'test_backup_name'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        mock_backup_os.assert_called_once_with(
            backup_opt.client_manager,
            'test-container',
            backup_opt.storage,
            backup_opt.temp_resource_prefix
        )
        mock_backup_os.return_value.backup_cinder.assert_called_once_with(
            'test_volume_id',
            name='test_backup_name',
            incremental=False,
            availability_zone=None,
            description="Backup created by Freezer for volume test_volume_id",
            metadata=mock.ANY
        )
        self.assertEqual('', metadata.get('cindernative_backup_az'))

    @mock.patch('freezer.openstack.backup.BackupOs')
    def test_execute_cindernative_with_container_template(
            self, mock_backup_os):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'cindernative'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'test_volume_id'
        backup_opt.project_id = 'test_project'
        backup_opt.cindernative_backup_container = (
            'freezer_{project_id}_{volume_id}')
        backup_opt.backup_name = 'test_backup_name'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        mock_backup_os.assert_called_once_with(
            backup_opt.client_manager,
            'freezer_test_project_test_volume_id',
            backup_opt.storage,
            backup_opt.temp_resource_prefix
        )
        mock_backup_os.return_value.backup_cinder.assert_called_once_with(
            'test_volume_id',
            name='test_backup_name',
            incremental=False,
            availability_zone=None,
            description="Backup created by Freezer for volume test_volume_id",
            metadata=mock.ANY
        )
        self.assertEqual('freezer_{project_id}_{volume_id}',
                         metadata.get('cindernative_backup_container'))

    def test_execute_cindernative_invalid_container(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'cindernative'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'test_volume_id'
        backup_opt.cindernative_backup_container = 'invalid/container/name'
        backup_opt.backup_name = 'test_backup_name'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.BackupJob,
                              backup_opt, backup_opt.storage)

    @mock.patch('freezer.openstack.backup.BackupOs')
    def test_execute_cindernative_default_backup_name(self, mock_backup_os):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'cindernative'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'test_volume_id'
        backup_opt.backup_name = config.DEFAULT_PARAMS['backup_name']
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        expected_name = 'freezer_cindernative_test_volume_id'
        self.assertEqual(expected_name, job.backup_name)
        self.assertEqual(expected_name, metadata.get('backup_name'))
        mock_backup_os.return_value.backup_cinder.assert_called_once_with(
            'test_volume_id',
            name=expected_name,
            incremental=False,
            availability_zone=None,
            description="Backup created by Freezer for volume test_volume_id",
            metadata=mock.ANY
        )

    @mock.patch('freezer.openstack.backup.BackupOs')
    def test_execute_cindernative_custom_backup_name_template(self,
                                                              mock_backup_os):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'cindernative'
        backup_opt.sync = False
        backup_opt.__version__ = '1.0.0'
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'test_volume_id'
        backup_opt.backup_name = 'custom_{mode}_{resource_id}'
        backup_opt.incremental = False
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'):
            job = jobs.BackupJob(backup_opt, backup_opt.storage)
            metadata = job.execute()

        expected_name = 'custom_cindernative_test_volume_id'
        self.assertEqual(expected_name, job.backup_name)
        self.assertEqual(expected_name, metadata.get('backup_name'))


class TestAdminJob(TestJob):
    def setUp(self):
        super(TestAdminJob, self).setUp()

    def test_validation_runs_before_client_creation(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = 'not-a-number'
        with mock.patch('freezer.common.client_manager.'
                        'get_client_manager') as cm:
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)
            cm.assert_not_called()

    def test_valid_input_reaches_client_creation(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = '2014-12-03T23:23:23'
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('freezer.common.client_manager.'
                        'get_client_manager') as cm:
            jobs.AdminJob(backup_opt, backup_opt.storage)
            cm.assert_called_once()

    def test_execute(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = '2014-12-03T23:23:23'
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            jobs.AdminJob(backup_opt, backup_opt.storage).execute()

    def test_validate_no_removal_option(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_invalid_remove_before_date(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = 'not-a-date'
        backup_opt.remove_from_date = None
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_invalid_remove_from_date(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = '2014-12-03'
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_conflicting_dates(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = '2014-12-03T23:23:23'
        backup_opt.remove_from_date = '2014-12-03T23:23:23'
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_date_and_days_conflict(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = '2014-12-03T23:23:23'
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = '5'
        with mock.patch('freezer.common.client_manager.'
                        'get_client_manager') as cm:
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)
            cm.assert_not_called()

    def test_validate_from_date_and_days_conflict(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = '2014-12-03T23:23:23'
        backup_opt.remove_older_than = '5'
        with mock.patch('freezer.common.client_manager.'
                        'get_client_manager') as cm:
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)
            cm.assert_not_called()

    def test_validate_bool_remove_older_than(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = True
        with mock.patch('freezer.common.client_manager.'
                        'get_client_manager'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_invalid_remove_older_than(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = 'not-a-number'
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_empty_date_with_days_conflict(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = ''
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = '5'
        with mock.patch('freezer.common.client_manager.'
                        'get_client_manager') as cm:
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)
            cm.assert_not_called()

    def test_validate_zero_days_accepted(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = 0
        with mock.patch('openstack.connection.Connection'):
            job = jobs.AdminJob(backup_opt, backup_opt.storage)
        self.assertIsNotNone(job.remove_timestamp)

    def test_validate_remove_older_than_inf(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = 'inf'
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_remove_older_than_nan(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = 'nan'
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_remove_older_than_negative(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = '-5'
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_remove_older_than_overflow(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = '1e300'
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_remove_timestamp_stored(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.remove_before_date = '2014-12-03T23:23:23'
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            job = jobs.AdminJob(backup_opt, backup_opt.storage)
            self.assertEqual(job.remove_timestamp,
                             utils.date_to_timestamp(
                                 '2014-12-03T23:23:23'))

    def test_validate_cindernative_with_fullbackup_rotation(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = 3
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            job = jobs.AdminJob(backup_opt, backup_opt.storage)
            self.assertIsNone(job.remove_timestamp)

    def test_validate_cindernative_with_remove_before_date(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = None
        backup_opt.remove_before_date = '2014-12-03T23:23:23'
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            job = jobs.AdminJob(backup_opt, backup_opt.storage)
            self.assertEqual(job.remove_timestamp,
                             utils.date_to_timestamp('2014-12-03T23:23:23'))

    def test_validate_cindernative_with_remove_older_than(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = None
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = '7'
        with mock.patch('openstack.connection.Connection'):
            job = jobs.AdminJob(backup_opt, backup_opt.storage)
            self.assertIsNotNone(job.remove_timestamp)

    def test_validate_cindernative_missing_vol_id(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = ''
        backup_opt.fullbackup_rotation = 3
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_cindernative_date_with_rotation_defaults_to_date(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = 3
        backup_opt.remove_before_date = '2014-12-03T23:23:23'
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            job = jobs.AdminJob(backup_opt, backup_opt.storage)
            self.assertEqual(job.remove_timestamp,
                             utils.date_to_timestamp('2014-12-03T23:23:23'))

    def test_validate_cindernative_invalid_rotation(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = 'invalid'
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_cindernative_negative_rotation(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = 0
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

        backup_opt.fullbackup_rotation = -1
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_validate_cindernative_boolean_rotation(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = True
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.AdminJob, backup_opt,
                              backup_opt.storage)

    def test_execute_cindernative_with_fullbackup_rotation(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = 3
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            with mock.patch('freezer.openstack.admin.AdminOs.'
                            'del_off_limit_fullbackup',
                            return_value=['fid1']) as mock_del:
                job = jobs.AdminJob(backup_opt, backup_opt.storage)
                res = job.execute()
                mock_del.assert_called_once_with('vol_1', 3, freezer_only=True)
                self.assertEqual({'deleted_freezer_backup_ids': ['fid1']}, res)

    def test_execute_cindernative_with_date_removal(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'vol_1'
        backup_opt.fullbackup_rotation = None
        backup_opt.remove_before_date = '2014-12-03T23:23:23'
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = None
        with mock.patch('openstack.connection.Connection'):
            with mock.patch('freezer.openstack.admin.AdminOs.'
                            'remove_cinderbackup_older_than',
                            return_value=['fid2']) as mock_del:
                job = jobs.AdminJob(backup_opt, backup_opt.storage)
                res = job.execute()
                mock_del.assert_called_once_with('vol_1',
                                                 job.remove_timestamp,
                                                 freezer_only=True)
                self.assertEqual({'deleted_freezer_backup_ids': ['fid2']}, res)

    def _cinder_admin_job(self, storage):
        backup_opt = commons.BackupOpt1()
        backup_opt.backup_media = 'cinder'
        backup_opt.cinder_vol_id = 'vol1'
        backup_opt.remove_before_date = None
        backup_opt.remove_from_date = None
        backup_opt.remove_older_than = '0'
        with mock.patch('openstack.connection.Connection'):
            return jobs.AdminJob(backup_opt, storage)

    def _local_storage(self):
        storage_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, storage_dir)
        return local.LocalStorage(storage_dir, storage_dir, 10000)

    def test_execute_cinder_reports_deleted_freezer_backups(self):
        storage = self._local_storage()
        backup_opt = commons.BackupOpt1()
        # A backup made with the record freezer-scheduler created...
        backup.BackupOs(backup_opt.client_manager, backup_opt.container,
                        storage, backup_opt.temp_resource_prefix).\
            backup_cinder_by_glance('vol1', freezer_backup_id='b1')
        # ...an earlier attempt of it, and one made without a record.
        storage.add_stream(
            [b'data'], 'vol1/1000',
            headers={backup.FREEZER_BACKUP_ID_HEADER: 'b1'})
        storage.add_stream([b'data'], 'vol1/2000', headers={})

        res = self._cinder_admin_job(storage).execute()

        self.assertEqual({'deleted_freezer_backup_ids': ['b1']}, res)
        self.assertEqual(
            [], os.listdir(os.path.join(storage.storage_path, 'vol1')))

    def test_execute_cinder_unreadable_headers(self):
        storage = self._local_storage()
        storage.add_stream(
            [b'data'], 'vol1/1000',
            headers={backup.FREEZER_BACKUP_ID_HEADER: 'b1'})
        job = self._cinder_admin_job(storage)

        with mock.patch.object(storage, 'get_stream_headers',
                               side_effect=IOError('unreadable')):
            res = job.execute()

        # The backup is removed all the same.
        self.assertEqual({'deleted_freezer_backup_ids': []}, res)
        self.assertEqual(
            [], os.listdir(os.path.join(storage.storage_path, 'vol1')))


class TestExecJob(TestJob):
    def setUp(self):
        super(TestExecJob, self).setUp()
        # init mock_popen
        self.popen = patch('freezer.utils.exec_cmd.subprocess.Popen')
        self.mock_popen = self.popen.start()
        self.mock_popen.return_value = mock.Mock()
        self.mock_popen.return_value.communicate = mock.Mock()
        self.mock_popen.return_value.communicate.return_value = ['some stderr']

    def tearDown(self):
        super(TestExecJob, self).tearDown()
        self.popen.stop()

    def test_execute_nothing_to_do(self):
        self.mock_popen.return_value.returncode = 0
        backup_opt = commons.BackupOpt1()
        backup_opt.command = 'ls '
        with mock.patch('openstack.connection.Connection'):
            jobs.ExecJob(backup_opt, backup_opt.storage).execute()

    def test_execute_script(self):
        self.mock_popen.return_value.returncode = 0
        backup_opt = commons.BackupOpt1()
        backup_opt.command = 'echo test'
        with mock.patch('openstack.connection.Connection'):
            jobs.ExecJob(backup_opt, backup_opt.storage).execute()

    def test_execute_raise(self):
        self.popen = patch('freezer.utils.exec_cmd.subprocess.Popen')
        self.mock_popen = self.popen.start()
        self.mock_popen.return_value.returncode = 1
        backup_opt = commons.BackupOpt1()
        backup_opt.command = 'echo test'
        with mock.patch('openstack.connection.Connection'):
            job = jobs.ExecJob(backup_opt, backup_opt.storage)
        self.assertRaises(Exception, job.execute)  # noqa


class TestRestoreJob(TestJob):
    def setUp(self):
        super(TestRestoreJob, self).setUp()

    def test_validate_cindernative_no_container(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'restore'
        backup_opt.action = 'restore'
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'test_volume_id'
        backup_opt.cindernative_backup_id = 'test_backup_id'
        backup_opt.container = None
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'):
            job = jobs.RestoreJob(backup_opt, backup_opt.storage)
            self.assertIsNotNone(job)

    def test_validate_non_cindernative_requires_container(self):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'restore'
        backup_opt.action = 'restore'
        backup_opt.backup_media = 'fs'
        backup_opt.restore_abs_path = '/tmp/restore'
        backup_opt.container = None
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'):
            self.assertRaises(ValueError, jobs.RestoreJob,
                              backup_opt, backup_opt.storage)

    @mock.patch('freezer.openstack.restore.RestoreOs')
    def test_execute_cindernative(self, mock_restore_os):
        backup_opt = commons.BackupOpt1()
        backup_opt.mode = 'restore'
        backup_opt.action = 'restore'
        backup_opt.backup_media = 'cindernative'
        backup_opt.cindernative_vol_id = 'test_volume_id'
        backup_opt.cindernative_backup_id = 'test_backup_id'
        backup_opt.container = None
        backup_opt.restore_from_date = None
        backup_opt.max_level = None
        backup_opt.always_level = None

        with mock.patch('openstack.connection.Connection'):
            job = jobs.RestoreJob(backup_opt, backup_opt.storage)
            job.execute()

        mock_restore_os.assert_called_once_with(backup_opt.client_manager)
        mock_restore_os.return_value.restore_cinder.assert_called_once_with(
            'test_volume_id',
            'test_backup_id',
            None
        )
