"""Fill ``station_code`` on the operational models from the station id registry.

Run it as many times as needed until the cutover: by default it only reports;
``--apply`` writes the codes it can resolve without ambiguity, and running it
again writes nothing new. ``--check`` fails while any contract, station
detail or alert rule lacks a verified code, which is the same condition the
cutover enforces.

How each row is resolved, and why only the registry is trusted, is in
``api.station_codes``.
"""

from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from api import station_codes
from api.station_codes import STATION_CODE_MODELS, Status

_COLUMNS = (Status.OK, Status.FILL, Status.STALE, Status.AMBIGUOUS, Status.MISSING)


class Command(BaseCommand):
    help = (
        "Report, and with --apply write, the station_code of contracts, "
        "station details, alert rules, alerts, broadcasts and action logs, "
        "resolved from respira_control.station_id_registry."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the codes resolved as 'fill'. Without it nothing is written.",
        )
        parser.add_argument(
            "--include-stale",
            action="store_true",
            help=(
                "With --apply, also rewrite 'stale' rows from their current "
                "station. Review them with --list first."
            ),
        )
        parser.add_argument(
            "--list",
            nargs="?",
            const="pending",
            choices=("pending", "all"),
            help=(
                "Print one line per row: every row not 'ok' (default), or every "
                "row with 'all'. Prints station codes and names; for an "
                "operator's terminal, not for logs."
            ),
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help=(
                "Exit with an error while any contract, station detail or alert "
                "rule has no verified code."
            ),
        )

    def handle(self, *args, **options):
        if options["include_stale"] and not options["apply"]:
            raise CommandError("--include-stale only makes sense with --apply.")

        sources = station_codes.load_code_sources()
        if sources.registry is None:
            self.stdout.write(
                self.style.WARNING(
                    f"Registry unavailable: {sources.registry_problem}. "
                    "No row can be resolved without it."
                )
            )

        resolutions = station_codes.plan(sources=sources)

        if options["apply"]:
            written, skipped = station_codes.apply(
                resolutions, include_stale=options["include_stale"]
            )
            self.stdout.write(f"Wrote {written} station code(s).")
            if skipped:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipped {skipped} row(s) changed since they were read; "
                        "run again to pick them up."
                    )
                )
            # Report the state after writing, so a second run shows the same
            # numbers as this one's result.
            resolutions = station_codes.plan(sources=sources)

        self._summary(resolutions)
        if options["list"]:
            self._list(resolutions, sources, every_row=options["list"] == "all")

        blockers = [r for r in resolutions if r.blocks_cutover]
        if blockers:
            message = (
                "Not ready for the cutover:\n"
                f"{station_codes.describe_blockers(blockers)}"
            )
            if options["check"]:
                raise CommandError(message)
            self.stdout.write(self.style.WARNING(message))
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    "Every contract, station detail and alert rule has a "
                    "verified station code."
                )
            )

    def _summary(self, resolutions):
        counts = Counter((r.model, r.status) for r in resolutions)
        header = f"{'model':<22}" + "".join(f"{s.value:>11}" for s in _COLUMNS)
        self.stdout.write(header)
        for model_name in STATION_CODE_MODELS:
            marker = "*" if model_name in station_codes.CUTOVER_BLOCKING_MODELS else ""
            line = f"{model_name + marker:<22}" + "".join(
                f"{counts[(model_name, s)]:>11}" for s in _COLUMNS
            )
            self.stdout.write(line)
        self.stdout.write("* must be all 'ok' before the cutover")

    def _list(self, resolutions, sources, every_row):
        for r in resolutions:
            if r.status == Status.OK and not every_row:
                continue
            name = sources.gold_name_by_id.get(r.station_id, "(not in gold)")
            self.stdout.write(
                f"{r.status.value:<10} {r.model} pk={r.pk} "
                f"institution={r.institution or '-'} "
                f"station_id={r.station_id} name={name!r} "
                f"stored={r.current_code or '-'} "
                f"registry={r.target_code or '-'}"
                + (f"  ({r.reason})" if r.reason else "")
            )
