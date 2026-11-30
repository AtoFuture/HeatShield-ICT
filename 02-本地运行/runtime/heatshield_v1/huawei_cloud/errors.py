"""Public cloud bridge errors contain stable codes, never credential details."""


class CloudBridgeError(RuntimeError):
    """Only stable error codes are exposed; never include authentication headers."""
