"""Single source of truth for the release version.

The desktop shell used to hold this in its Cargo manifest. With the shell
gone, the server binary is the product, so the version lives here. The
release workflow greps this file and refuses to build a tag that disagrees.
"""

__version__ = "1.8.0"

# The version of the protocol that spec/ describes, which GET /api/status answers;
# spec/README.md says what raises it. tests/integration/spec_walk.py holds the two equal.
PROTOCOL_VERSION = "1.0.0"
