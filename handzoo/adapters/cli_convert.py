"""`handzoo convert` — the CLI adapter. All logic lives in `handzoo.core`.

The output contract here is deliberate: **never print an unqualified PASS.** A tool whose
promise is "refuses to hand you broken LaTeX" trains its reader to relax exactly where it is
weakest, and this one is weakest at semantics — output that is well-formed and false. Every
verdict therefore names what was *not* checked.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..core import pipeline, store
from ..core.assemble import assemble
from ..core.corrections import protected_pages
from ..core.pipeline import PageOutcome
from ..core.recognize.litellm_route import ollama_recognizer
from ..core.recognize.ollama_vlm import DEFAULT_MODEL, swap_pressure

SWAP_WARNING = 0.85


def _preflight(stream) -> None:
    """Report host conditions that have previously produced nondeterminism.

    A host deep in swap does not fail loudly; it produces blank pages and stalls that look
    like hard content. Saying so up front is cheaper than diagnosing it later.
    """
    swap = swap_pressure()
    if swap is not None and swap >= SWAP_WARNING:
        print(f"warning: swap at {swap:.0%}. Recognition on a swapping host has produced "
              "blank pages and multi-minute stalls that look like page problems.",
              file=stream)


def _format(outcome: PageOutcome) -> str:
    if not outcome.done:
        return f"page {outcome.page:>4}  ERROR  {outcome.error}"
    marks = "  ".join(f"{name}={state}" for name, state in outcome.gates.items())
    # `.get` with an explicit fallback rather than `[...]`: a new verdict added elsewhere
    # should not crash a run three hours in. `excluded` is spelled out because it is a
    # decision, not a defect, and the line a reader scans should say which.
    label = {"pass": "ok  ", "unverified": "?   ", "fail": "FAIL",
             "excluded": "CUT "}.get(outcome.verdict, "????")
    if outcome.verdict == "excluded":
        return f"page {outcome.page:>4}  {label}  excluded by request — not transcribed"
    return f"page {outcome.page:>4}  {label}  {marks}"


def main(argv: list[str] | None = None, *, stream=None) -> int:
    stream = stream or sys.stdout
    parser = argparse.ArgumentParser(
        prog="handzoo",
        description="Convert handwritten pages to LaTeX, refusing output that does not build.")
    parser.add_argument("pdf", type=Path)
    parser.add_argument("-o", "--out", type=Path, default=Path("out"))
    parser.add_argument("--pages", help="page range, e.g. 3-9 or 4")
    parser.add_argument("--standalone", action="store_const", const="standalone",
                        dest="mode", default="fragment",
                        help="emit a complete document; the default is a fragment for "
                             "assembly with \\input")
    parser.add_argument("--exclude", metavar="PAGES",
                        help="pages to cut entirely, as 1,4 or 1-3,7. They are never sent to "
                             "a recognizer and never transcribed — use this for pages that "
                             "are not yours to reproduce. They still appear in chapter.tex "
                             "as a visible marker.")
    parser.add_argument("--replace", metavar="PAGES",
                        help="re-recognize these pages even though they carry your "
                             "corrections, overwriting them. Without it a run keeps any page "
                             "you have edited, cropped, accepted or are part way through "
                             "editing.")
    parser.add_argument("--resume", action="store_true",
                        help="skip pages already recorded in the manifest")
    parser.add_argument("--provider", choices=("ollama", "gemini", "anthropic"),
                        default="ollama",
                        help="ollama runs locally; gemini and anthropic SEND PAGE IMAGES "
                             "OFF THIS MACHINE. "
                             "Local is the default because the manuscripts are unpublished "
                             "(constraint 7); the cloud provider is opt-in and says so.")
    parser.add_argument("--model", default=None,
                        help="defaults to the provider's own default")
    parser.add_argument("--dpi", type=int, default=150)
    parser.add_argument("--preamble", type=Path, metavar="FILE",
                        help="build this project inside your own preamble. The engine is "
                             "derived from it -- a preamble loading unicode-math or fontspec "
                             "cannot run on pdflatex, so lualatex is used. Copied into the "
                             "project, so a later edit to the original cannot silently change "
                             "what this project produces.")
    parser.add_argument("--class", dest="document_class", default="article", metavar="NAME",
                        help="document class to prepend when --preamble has no "
                             "\\documentclass line (default: article)")
    args = parser.parse_args(argv)

    first, last = _parse_range(args.pages)
    from ..core.target import Target
    if args.preamble is not None:
        if not args.preamble.exists():
            print(f"error: no such preamble: {args.preamble}", file=stream)
            return 2
        target = Target.from_file(args.preamble, document_class=args.document_class)
        target.save(args.out)
    else:
        target = Target.load(args.out)
    if target.origin not in ("generated", "supplied"):
        where = Path(target.origin)
        print(f"preamble: {target.origin} -> {target.engine}", file=stream)
        if target.added_document_class:
            print(f"          \\documentclass{{{args.document_class}}} was added; the file "
                  "had none", file=stream)
        if target.drifted_from(where):
            # The project builds from its copy. Saying so is the whole point: a preamble that
            # has moved on is a difference the author can see rather than discover.
            print(f"          note: {where.name} has changed since this project adopted it. "
                  "The copy in the project is what builds; re-run with --preamble to adopt "
                  "the new one.", file=stream)

    if store.extent(args.out) is not None:
        # A project that has had a PDF appended places pages by *project* number; this command
        # places them by the file's, and would write page 3 of a new file over page 3 of the
        # project. The surface knows the difference.
        print(f"error: {args.out} is managed by imports (it has pages appended from more than "
              "one PDF). Add pages from the review surface: handzoo-ui " + str(args.out),
              file=stream)
        return 2
    _preflight(stream)

    from ..core.lexicon import discover as _discover_lexicon
    lexicon = _discover_lexicon(args.out)

    try:
        if args.provider == "gemini":
            from ..core.recognize.gemini_vlm import DEFAULT_MODEL as GEMINI_DEFAULT
            from ..core.recognize.gemini_vlm import GeminiRecognizer
            recognizer = GeminiRecognizer(model=args.model or GEMINI_DEFAULT)
            print(f"provider: gemini/{recognizer.model} — page images are being sent to "
                  "Google.\n           Local-first is the default for a reason; this run is "
                  "not local.", file=stream)
        elif args.provider == "anthropic":
            from ..core.recognize.anthropic_vlm import DEFAULT_MODEL as CLAUDE_DEFAULT
            from ..core.recognize.anthropic_vlm import AnthropicRecognizer
            recognizer = AnthropicRecognizer(model=args.model or CLAUDE_DEFAULT)
            print(f"provider: anthropic/{recognizer.model} — page images are being sent to "
                  "Anthropic.\n           Local-first is the default for a reason; this run is "
                  "not local.", file=stream)
        else:
            recognizer, route = ollama_recognizer(model=args.model or DEFAULT_MODEL,
                                                  lexicon_tokens=lexicon.tokens)
            if route:
                print(route, file=stream)
            if lexicon:
                # Announced, because it changes the prompt and therefore the output. A silent
                # prompt change makes two runs incomparable with nothing to say why.
                print(f"lexicon: {len(lexicon.tokens)} author shorthand(s) named to the "
                      "recognizer — tokens only, never their meanings.", file=stream)
    except ValueError as exc:
        print(f"error: {exc}", file=stream)
        return 2

    try:
        excluded = pipeline.parse_excluded(args.exclude)
        replacing = pipeline.parse_excluded(args.replace)
    except ValueError as exc:
        print(f"error: {exc}", file=stream)
        return 2
    if excluded:
        print(f"excluding {len(excluded)} page(s): they will not be sent to a recognizer.",
              file=stream)
    # Announced, because kept silently is the mirror image of overwritten silently: the author
    # re-runs to pick up a new page and cannot tell why an old one did not change. The keeping
    # itself happens inside `convert`, so it does not depend on this message being printed.
    kept = {n: why for n, why in protected_pages(args.out).items()
            if n not in replacing and first <= n <= (last or n)}
    if kept:
        pages = ", ".join(f"{n} ({why})" for n, why in sorted(kept.items()))
        print(f"keeping {len(kept)} page(s) with your work on them: {pages}.\n"
              f"  A run never overwrites these. To re-recognize one on purpose: "
              f"--replace {min(kept)}", file=stream)

    failed = unverified = errored = excluded_seen = 0
    done: list[pipeline.PageOutcome] = []
    skipped: list[pipeline.Kept] = []
    for outcome in pipeline.convert(args.pdf, args.out, recognizer, target=target,
                                    first=first, last=last, exclude=excluded,
                                    replacing=replacing, on_kept=skipped.append,
                                    mode=args.mode, resume=args.resume, dpi=args.dpi):
        print(_format(outcome), file=stream, flush=True)
        done.append(outcome)
        errored += not outcome.done
        if outcome.done:
            if outcome.verdict == "excluded":
                excluded_seen = excluded_seen + 1
                continue
            failed += outcome.verdict == "fail"
            unverified += outcome.verdict == "unverified"

    # Reported after the run, because only the run knows: the comparison needs the fresh
    # render and the recorded one in the same moment, and by the time anyone looks afterwards
    # the stored image is the new one. Kept pages were announced before the run; this says
    # what became of the source underneath them.
    if changed := sorted(k.page for k in skipped if k.drift == "changed"):
        listed = ", ".join(str(n) for n in changed)
        # "since this correction was last checked against the page", not "since you wrote it":
        # an affirmation moves that point forward, so the older wording would be false for
        # any page the author has already vouched for once.
        print(f"\n  ⚠ page {listed}: the source page has CHANGED since this correction was "
              f"last checked against it.\n"
              f"    Your text was kept and is untouched — but the page it describes has "
              f"moved.\n    Open the page in handzoo-ui and say the correction still holds, "
              f"or re-read it: --replace {changed[0]}", file=stream)
    if unknown := sorted(k.page for k in skipped if k.drift == "unknown"):
        # Not folded into "unchanged": a comparison that could not run must never read as one
        # that found nothing (constraint #6). Every project on disk starts here, because their
        # manifests predate `page_hash` -- and saying so forever, with no way out, is what the
        # affirmation fixes. Per page, by the author's decision: no bulk baseline exists.
        print(f"  · page {', '.join(str(n) for n in unknown)}: not checked for drift — "
              f"recorded before page hashes existed, or read at another --dpi.\n"
              f"    handzoo-ui can record that the correction still holds for the page as "
              f"it now stands.", file=stream)

    if done:
        # The chapter is the run as it stands, not what this invocation happened to produce.
        # A resumed page is skipped rather than yielded, so assembling `done` left every page
        # an earlier invocation finished out of the chapter, with no placeholder -- the l11
        # run's chapter began at page 3.
        gone: list[tuple[int, str]] = []
        master = assemble(args.out, pipeline.read_manifest(args.out),
                          on_absent=lambda page, why: gone.append((page, why)))
        print(f"\nassembled -> {master.name}  (pages that failed appear as placeholders, "
              "never silently omitted)", file=stream)
        if gone:
            # The chapter says this in itself, but a chapter is only read when someone opens
            # it and the author reads the terminal. These pages passed their gates -- the
            # wording must not send anyone looking at the recognizer.
            print(f"\n  ⚠ {len(gone)} page(s) passed their gates but no text was found on "
                  f"disk:", file=stream)
            for page, why in gone:
                print(f"    · page {page}: {why}", file=stream)
            print("    Each appears in the chapter as a placeholder, so the document still "
                  "builds.", file=stream)

    print("\nGates prove these documents build. They do not prove the transcription is "
          "correct:\nsilent substitution — a mark replaced rather than dropped — is not "
          "checked by anything here.", file=stream)
    if unverified:
        print(f"{unverified} page(s) unverified: a gate could not run, which is neither a "
              "pass nor a failure. Fragments cannot be compiled in isolation — use "
              "--standalone to check one.", file=stream)
    if failed or errored:
        print(f"{failed} page(s) failed a gate, {errored} could not be recognized. "
              "Failing pages are written as .fail.tex so a build cannot consume them.",
              file=stream)
    return 1 if (failed or errored) else 0


def _parse_range(spec: str | None) -> tuple[int, int | None]:
    if not spec:
        return 1, None
    if "-" in spec:
        lo, _, hi = spec.partition("-")
        return int(lo), int(hi)
    return int(spec), int(spec)


if __name__ == "__main__":
    raise SystemExit(main())
