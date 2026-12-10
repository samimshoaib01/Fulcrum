import argparse
from getpass import getpass

from sqlalchemy.exc import IntegrityError

from fulcrum.config import Settings
from fulcrum.storage.database import make_engine
from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID

from .migration import migrate
from .store import AccessStore


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate Fulcrum or provision local user accounts.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="Upgrade the database schema.")
    create = commands.add_parser("create-user", help="Create a user with a password entered interactively.")
    create.add_argument("username")
    create.add_argument("--claim-legacy", action="store_true", help="Own the workspace containing pre-upgrade data.")
    claim = commands.add_parser("claim-legacy", help="Assign the migrated workspace to an existing user.")
    claim.add_argument("username")
    args = parser.parse_args()
    engine = make_engine(Settings().database_url)
    try:
        if args.command == "migrate":
            migrate(engine)
            print("Database schema is current.")
        elif args.command == "create-user":
            password = getpass("Password: ")
            if password != getpass("Confirm password: "):
                parser.error("Passwords did not match.")
            workspace = LEGACY_WORKSPACE_ID if args.claim_legacy else None
            AccessStore(engine).create_user(args.username, password, own_workspace=workspace)
            print("User created.")
        else:
            AccessStore(engine).claim_workspace(args.username, LEGACY_WORKSPACE_ID)
            print("Migrated workspace assigned.")
    except IntegrityError:
        parser.error("The account already exists or a database constraint rejected the operation.")
    except ValueError as error:
        parser.error(str(error))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
