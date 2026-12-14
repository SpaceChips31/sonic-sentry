"""Exercise shared media transfers with separate Sonic Sentry and Picard UIDs."""
import os
import stat
import subprocess
import tempfile
from pathlib import Path

assert os.geteuid()==0,"Run this test container with --user 0:0; production remains non-root"

WORKER = r"""
import os,json,stat,subprocess,wave
from pathlib import Path
root=Path(os.environ['PERMISSIONS_ROOT'])
os.umask(0o077)
from app.database import engine,SessionLocal
from app.migrations import initialize_database
from app.services.importer import import_report
from app.services import file_workflow, file_tasks
from app.models import FileTransfer
from sqlalchemy import select
initialize_database(engine)
inherit = os.environ['SONIC_PERMISSIONS_MODE'] == 'inherit'
source = root / ('quarantine' if inherit else 'inbox') / 'Album'
(source/'CD1'/'Empty').mkdir(parents=True)
with wave.open(str(source/'CD1'/'track.wav'),'wb') as audio:
    audio.setparams((1,2,44100,0,'NONE','not compressed'))
    audio.writeframes(b'\0\0'*4410)
subprocess.run(['flac','--silent',str(source/'CD1'/'track.wav')],check=True)
report=root/'reports'/'report.json'
report.write_text(json.dumps({'schema_version':1,'release':str(source),'files':[{'path':str(source/'CD1'/'track.flac'),'status':'PASS','integrity':{'ok':True}}]}))
release=import_report(report)
for directory in (source,source/'CD1',source/'CD1'/'Empty'):
    directory.chmod(0o700)
for file in (source/'CD1').iterdir():
    if file.is_file():file.chmod(0o600)
# Named source ACL must not be imported into the destination.
subprocess.run(['setfacl','-m','u:30003:r--,g::---,m::---',str(source/'CD1'/'track.flac')],check=True)
publication = os.environ['PUBLICATION']
if inherit and publication != 'denied':
    plan = file_tasks.preflight([release.id], 'approved')
    assert plan['ready'], plan
    assert plan['rows'][0]['media_gid'] == 10000
if publication == 'portable':
    import errno
    def unsupported(*args):
        raise OSError(errno.EINVAL, 'simulated unsupported rename')
    file_workflow.rename_exclusive = unsupported
if inherit and publication == 'native':
    native_rename = file_workflow.rename_exclusive
    def interrupted(*args):
        raise PermissionError('simulated publication failure')
    file_workflow.rename_exclusive = interrupted
    try:
        file_workflow.move_release(release.id, 'STAGING')
    except file_workflow.FileOperationError as exc:
        assert 'simulated publication failure' in str(exc)
    else:
        raise AssertionError('Expected interrupted transfer')
    assert (source / 'CD1' / 'track.flac').exists()
    with SessionLocal() as session:
        transfer = session.scalar(select(FileTransfer))
        assert transfer.state == 'NEEDS_ATTENTION'
        assert (Path(transfer.temporary_path) / 'CD1' / 'track.flac').exists()
    file_workflow.rename_exclusive = native_rename
    destination = file_workflow.resume_transfer(transfer.id)
    assert destination == root / 'staging' / 'Album'
else:
    destination = None
try:
    if destination is None:
        destination = file_workflow.move_release(release.id, 'STAGING')
except file_workflow.FileOperationError:
    if os.environ.get('EXPECT_FAILURE')!='yes':raise
    assert (source/'CD1'/'track.flac').exists()
    with SessionLocal() as session:assert session.scalar(select(FileTransfer)).state=='NEEDS_ATTENTION'
    print('Permission denial retained the originals', flush=True)
else:
    assert os.environ.get('EXPECT_FAILURE')!='yes'
    gid = 10000 if inherit else 110000
    directory_mode = 0o2770 if inherit else 0o2775
    file_mode = 0o660 if inherit else 0o664
    for directory in (destination, destination/'CD1', destination/'CD1'/'Empty'):
        assert stat.S_IMODE(directory.stat().st_mode) == directory_mode
        assert directory.stat().st_gid == gid
    track = destination / 'CD1' / 'track.flac'
    assert stat.S_IMODE(track.stat().st_mode) == file_mode and track.stat().st_gid == gid
    acl=subprocess.check_output(['getfacl','-cp',str(track)],text=True)
    assert 'user:30003:' not in acl
    assert 'user:30004:' in acl  # Keep named destination ACLs.
    assert not source.exists()
"""

PICARD = r"""
import os,subprocess
from pathlib import Path
root=Path(os.environ['PERMISSIONS_ROOT'])
gid = 10000 if os.environ['SONIC_PERMISSIONS_MODE'] == 'inherit' else 110000
folder=root/'staging'/'Album'
track=folder/'CD1'/'track.flac'
with track.open('rb') as file:assert file.read(4)==b'fLaC'
subprocess.run(['metaflac','--set-tag=TITLE=Edited by Picard user',str(track)],check=True)
subprocess.run(['flac','--silent','--test',str(track)],check=True)
(folder/'CD1').rename(folder/'Disc 1')
(folder/'Picard created').mkdir()
assert (folder/'Picard created').stat().st_gid == gid
assert (folder/'Picard created').stat().st_mode & 0o770==0o770
(folder/'Picard created'/'new.txt').write_bytes(b'shared')
assert (folder/'Picard created'/'new.txt').stat().st_mode & 0o660==0o660
assert (folder/'Disc 1'/'track.flac').stat().st_gid == gid
print('Separate Picard UID read, tagged, traversed and renamed successfully',flush=True)
"""


def identity(uid,gid,groups):
    def drop():
        os.setgroups(groups)
        os.setgid(gid)
        os.setuid(uid)
    return drop


def staging_permissions(path):
    info = path.stat()
    acl = subprocess.check_output(['getfacl', '-cp', str(path)], text=True)
    return info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), acl


for policy in ('enforce', 'inherit'):
    for publication in ('native', 'portable', 'denied'):
        with tempfile.TemporaryDirectory(prefix='sonic-permissions-test-') as temporary:
            root = Path(temporary)
            root.chmod(0o755)
            staging = root / 'staging'
            gid = 10000 if policy == 'inherit' else 110000
            for name in ('data', 'reports', 'uploads', 'inbox', 'staging', 'quarantine', 'rejected', 'trash'):
                path = root / name
                path.mkdir()
                os.chown(path, 10001, gid if path == staging else 10001)
                path.chmod(0o2775 if path == staging else 0o755)
            if policy == 'inherit':
                # The worker has access through a named ACL on a directory owned by another user.
                os.chown(staging, 20002, gid)
                staging.chmod(0o2770)
                access = 'r-x' if publication == 'denied' else 'rwx'
                subprocess.run(['setfacl', '-m',
                    f'u:10001:{access},d:u::rwx,d:g::rwx,d:m::rwx,d:o::---,d:u:30004:r-x',
                    str(staging)], check=True)
            else:
                # Enforce repairs inherited owning-group access while retaining named ACLs.
                subprocess.run(['setfacl', '-d', '-m', 'u::rwx,g::---,m::rwx,o::r-x,u:30004:r-x',
                    str(staging)], check=True)
            before = staging_permissions(staging)
            env = {**os.environ, 'PERMISSIONS_ROOT': str(root), 'PUBLICATION': publication,
                'SONIC_PERMISSIONS_MODE': policy,
                'SONIC_MEDIA_GID': '119999' if publication == 'denied' else '110000',
                'LOSSLESS_VALIDATOR_DATA_DIR': str(root/'data'), 'LOSSLESS_REPORT_ROOT': str(root/'reports'),
                'LOSSLESS_UPLOAD_ROOT': str(root/'uploads'), 'LOSSLESS_SOURCE_ROOTS': str(root/'inbox'),
                'LOSSLESS_MOVABLE_ROOTS': str(root/'inbox'), 'LOSSLESS_STAGING_ROOT': str(staging),
                'LOSSLESS_QUARANTINE_ROOT': str(root/'quarantine'), 'LOSSLESS_REJECTED_ROOT': str(root/'rejected'),
                'LOSSLESS_TRASH_ROOT': str(root/'trash'), 'LOSSLESS_FILE_OPERATIONS': 'true'}
            if publication == 'denied':
                env['EXPECT_FAILURE'] = 'yes'
            worker_groups = [] if policy == 'inherit' else [gid]
            subprocess.run(['python', '-c', WORKER], env=env, preexec_fn=identity(10001, 10001, worker_groups), check=True)
            if policy == 'inherit':
                assert staging_permissions(staging) == before
            if publication != 'denied':
                subprocess.run(['python', '-c', PICARD], env=env, preexec_fn=identity(20002, 20002, [gid]), check=True)
print('Permissions regression passed for enforce and inherit, native and portable publication, denial and recovery')
