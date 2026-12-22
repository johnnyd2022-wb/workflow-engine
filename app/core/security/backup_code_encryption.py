"""Encryption utilities for 2FA backup codes

Uses Fernet (symmetric encryption) for secure storage of backup codes.
Fernet provides authenticated encryption with AES 128 in CBC mode.
"""

import base64

from cryptography.fernet import Fernet, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC


class BackupCodeEncryption:
    """Encryption service for 2FA backup codes"""

    def __init__(self, encryption_key: str | None = None):
        """Initialize encryption with a key

        Args:
            encryption_key: Base64-encoded Fernet key, or None for the configured key
                (``BACKUP_CODE_ENCRYPTION_KEY``: the environment, else KeePassXC on local and test;
                see ``Config.backup_code_encryption_key``). There is no built-in default.
        """
        if encryption_key:
            self.fernet = MultiFernet([Fernet(encryption_key.encode())])
        else:
            from app.utils.config_loader import config

            # New codes are sealed under the current key; a previous key (set only while
            # `workflow rotate-encryption-keys` runs) still opens codes sealed before.
            keys = (config.backup_code_encryption_key, *config.backup_code_previous_keys)
            self.fernet = MultiFernet([self.fernet_for(key) for key in keys])

    @classmethod
    def fernet_for(cls, key_material: str) -> Fernet:
        """The Fernet for one configured key: used as-is when it is a Fernet key, else derived from it."""
        try:
            return Fernet(key_material.encode())
        except Exception:
            return cls._derive_fernet_key(key_material)

    @staticmethod
    def _derive_fernet_key(password: str, salt: bytes | None = None) -> Fernet:
        """Derive a Fernet key from a password using PBKDF2

        Args:
            password: Password string to derive key from
            salt: Optional salt (defaults to a fixed salt for consistency)

        Returns:
            Fernet instance with derived key
        """
        if salt is None:
            # Use a fixed salt for consistency (in production, consider storing salt separately)
            salt = b"workflow-engine-backup-code-salt"

        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=100000,  # High iteration count for security
        )
        key = base64.urlsafe_b64encode(kdf.derive(password.encode()))
        return Fernet(key)

    @staticmethod
    def generate_fernet_key() -> str:
        """Generate a new Fernet key for production use

        Returns:
            Base64-encoded Fernet key (safe to store in environment variable)
        """
        return Fernet.generate_key().decode()

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a backup code

        Args:
            plaintext: Plaintext backup code to encrypt

        Returns:
            Encrypted backup code (base64-encoded)
        """
        encrypted = self.fernet.encrypt(plaintext.encode())
        return encrypted.decode()

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt a backup code

        Args:
            ciphertext: Encrypted backup code (base64-encoded)

        Returns:
            Decrypted backup code

        Raises:
            Exception: If decryption fails (invalid key, tampered data, etc.)
        """
        decrypted = self.fernet.decrypt(ciphertext.encode())
        return decrypted.decode()

    def rotate(self, ciphertext: str) -> str:
        """Re-seal a stored code under the current key (raises InvalidToken when no configured key opens it)."""
        return self.fernet.rotate(ciphertext.encode()).decode()
