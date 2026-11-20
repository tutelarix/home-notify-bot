"""
Use one canonical Windows credential and handle copies left by older launchers.
"""

from importlib import import_module

_CREDENTIAL_NOT_FOUND = 1168


class WindowsCredentials:
    """
    Read and write generic credentials using Windows Credential Manager.
    """

    def __init__(self) -> None:
        """
        Load Windows credential APIs when the launcher needs them.
        """
        self._credentials = import_module("win32ctypes.pywin32.win32cred")
        self._errors = import_module("win32ctypes.pywin32.pywintypes")

    def _read(self, target: str) -> dict[str, object] | None:
        try:
            record: dict[str, object] | None = self._credentials.CredRead(
                TargetName=target, Type=self._credentials.CRED_TYPE_GENERIC
            )
        except self._errors.error as error:
            if error.winerror == _CREDENTIAL_NOT_FOUND:
                return None
            raise
        return record

    def _remove_owned(self, target: str, username: str) -> bool:
        record = self._read(target)
        if record is None or record.get("UserName") != username:
            return False
        try:
            self._credentials.CredDelete(
                TargetName=target, Type=self._credentials.CRED_TYPE_GENERIC
            )
        except self._errors.error as error:
            if error.winerror == _CREDENTIAL_NOT_FOUND:
                return False
            raise
        return True

    def get_password(self, service: str, username: str) -> str | None:
        """
        Read the credential at the canonical target.

        :param service: Canonical Windows target name.
        :param username: Expected account name.
        :return: The stored password or None if absent.
        """
        record = self._read(service)
        if record is None or record.get("UserName") != username:
            return None
        blob = record.get("CredentialBlob")
        if not isinstance(blob, bytes):
            raise TypeError("Invalid Windows credential data.")
        return blob.decode("utf-16-le")

    def set_password(self, service: str, username: str, password: str) -> None:
        """
        Remove an old backup and update the canonical target in place.

        :param service: Canonical Windows target name.
        :param username: Account name owned by the launcher.
        :param password: New credential value.
        """
        existing = self._read(service)
        if existing is not None and existing.get("UserName") != username:
            raise OSError("The Windows credential target belongs to another account.")
        self._remove_owned(f"{username}@{service}", username)
        self._credentials.CredWrite(
            {
                "Type": self._credentials.CRED_TYPE_GENERIC,
                "TargetName": service,
                "UserName": username,
                "CredentialBlob": password,
                "Persist": self._credentials.CRED_PERSIST_LOCAL_MACHINE,
            },
            0,
        )

    def delete_password(self, service: str, username: str) -> bool:
        """
        Remove both the canonical target and any legacy backup.

        :param service: Canonical Windows target name.
        :param username: Account name owned by the launcher.
        :return: Whether either target was removed.
        """
        legacy_removed = self._remove_owned(f"{username}@{service}", username)
        primary_removed = self._remove_owned(service, username)
        return legacy_removed or primary_removed
