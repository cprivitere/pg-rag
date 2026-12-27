import argparse
import sys


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="pgrag",
        description="Project Gorgon knowledge base: fetch data.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("download-cdn", help="Fetch CDN JSON exports to data/cdn/")
    p.set_defaults(func=_download_cdn)

    p = sub.add_parser("download-wiki", help="Fetch wiki pages to data/wiki/ (slow)")
    p.add_argument(
        "--full",
        action="store_true",
        help="Ignore resume checkpoint and refetch everything",
    )
    p.add_argument(
        "--categories",
        action="store_true",
        help="Use legacy category-based enumeration instead of allpages",
    )
    p.add_argument(
        "--enumerate-only",
        action="store_true",
        help="Enumerate/count pages only; do not fetch content",
    )
    p.set_defaults(func=_download_wiki)

    args = parser.parse_args()
    rc = args.func(args)
    sys.exit(rc if isinstance(rc, int) else 0)


def _download_cdn(args) -> int:
    from pgrag.loaders.download_cdn import download_cdn

    download_cdn()
    return 0


def _download_wiki(args) -> int:
    from pgrag.loaders.download_wiki import main as sync_wiki

    return sync_wiki(
        full=args.full,
        allpages=not args.categories,
        enumerate_only=args.enumerate_only,
    )


if __name__ == "__main__":
    main()
