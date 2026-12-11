import stat

import pytest

from subaru_mcp import errors
from subaru_mcp.errors import CarError
from subaru_mcp.private_files import read_private_file, write_private_file


def test_a_missing_file_reads_as_none(tmp_path):
    assert read_private_file(tmp_path / "nothing", "Test file") is None


def test_written_files_are_private_and_read_back(tmp_path):
    path = tmp_path / "state" / "thing"
    write_private_file(path, "hello\n")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert read_private_file(path, "Test file") == "hello\n"


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_a_file_others_can_read_is_refused(tmp_path, mode):
    path = tmp_path / "state" / "thing"
    write_private_file(path, "hello\n")
    path.chmod(mode)
    with pytest.raises(CarError) as raised:
        read_private_file(path, "Test file")
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert f"chmod 600 {path}" in raised.value.message
