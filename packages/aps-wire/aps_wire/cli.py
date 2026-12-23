"""
CLI entrypoint for `aps-wire` (`aps-wire --configure`, `--login`, `--sync-token`, `--version`).
"""
import argparse
import sys

from . import __version__
from .auth import (
    DEFAULT_3LO_SCOPES,
    TOKEN_CACHE_OBJECT_KEY,
    configure_credentials,
    get_3legged_token,
    get_access_token,
    resolve_aps_credentials,
)
from .oss import get_state_bucket_key


def cli_main(argv=None):
    raw_argv = sys.argv[1:] if argv is None else list(argv)

    parser = argparse.ArgumentParser(
        prog="aps-wire",
        description="Manage Autodesk Platform Services (APS) OS keychain credentials and 3-legged OAuth tokens.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  aps-wire --configure
  aps-wire --login
  aps-wire --login --scopes "data:read data:write account:read"
  aps-wire --sync-token""",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--configure",
        action="store_true",
        help="Prompt for APS_CLIENT_ID and APS_CLIENT_SECRET and store them in the OS keychain.",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Authenticate 3-legged OAuth in the browser and cache the refresh token in the OS keychain.",
    )
    parser.add_argument(
        "--sync-token",
        action="store_true",
        help="Authenticate 3-legged OAuth and sync the refresh token to persistent cloud OSS storage.",
    )
    parser.add_argument(
        "--scopes",
        default=DEFAULT_3LO_SCOPES,
        help=f"OAuth scopes for --login or --sync-token (default: '{DEFAULT_3LO_SCOPES}').",
    )

    args = parser.parse_args(raw_argv)

    if not (args.configure or args.login or args.sync_token):
        parser.print_help()
        return

    if args.configure:
        configure_credentials()

    if args.sync_token:
        try:
            cid, csecret = resolve_aps_credentials()
            tok_2lo = get_access_token(cid, csecret)
            get_3legged_token(
                cid,
                csecret,
                token_2legged=tok_2lo,
                headless=False,
                sync_to_cloud=True,
                scopes=args.scopes,
            )
        except Exception as e:
            print(f"Error syncing 3-legged OAuth token: {e}", file=sys.stderr)
            sys.exit(1)
        print(
            f"3-legged OAuth token is valid and synced to persistent cloud bucket '{get_state_bucket_key(cid)}/{TOKEN_CACHE_OBJECT_KEY}'."
        )
        return

    if args.login:
        try:
            cid, csecret = resolve_aps_credentials()
            get_3legged_token(
                cid,
                csecret,
                headless=False,
                sync_to_cloud=False,
                scopes=args.scopes,
            )
        except Exception as e:
            print(f"Error obtaining 3-legged OAuth token: {e}", file=sys.stderr)
            sys.exit(1)
        print("3-legged OAuth token is valid and cached in your OS keychain.")


if __name__ == "__main__":
    cli_main()
