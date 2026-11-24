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


class BackupStatus:
    """Status of a backup record in freezer-api.

    Not to be confused with the status of a Cinder backup, which Cinder
    sets and freezer only reads.
    """

    # Created by freezer-scheduler before the backup runs.
    CREATING = 'creating'
    # Set by the agent once the backup is done.
    AVAILABLE = 'available'


# Key of the agent's result that lists the freezer-api backup records of
# the backups it removed, for freezer-scheduler to delete them.
DELETED_BACKUP_IDS = 'deleted_freezer_backup_ids'
