"""The handoff surface, and the launch route that consumes one.

Kept in one module because they are two halves of a single contract: a handoff
is captured here, and `POST /api/launch` is the only thing that consumes it.
Splitting them would put the id that ties them together across a module
boundary for no gain.

An `APIRouter` factory rather than a module-level router, for the same reason
as `routes_schedule`: every handler closes over the store, config, and injected
launcher that `create_app` owns, and `notify` stays a callable so the
`app.state.notifier` lookup is as lazy as it was inline.
"""

import dataclasses
import logging
from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Response

from bridge import drift, launcher, spool
from bridge.config import Config
from bridge.firing import LaunchFn, fire
from bridge.models import Handoff
from bridge.registry import display_name, resolve_project
from bridge.schemas import HandoffIn, HandoffPatch, LaunchIn
from bridge.store import Store, now_epoch

log = logging.getLogger(__name__)

_HANDOFF_FIELDS = frozenset(f.name for f in dataclasses.fields(Handoff))


def build_router(
    *,
    store: Store,
    cfg: Config,
    launch_fn: LaunchFn,
    notify: Callable[[], None],
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/handoff", status_code=201)
    def post_handoff(body: HandoffIn):
        h = Handoff(
            id=body.id,
            project_path=body.project_path,
            next_prompt=body.next_prompt,
            source_session_id=body.session_id,
            summary=body.summary,
            suggested_model=body.suggested_model,
            suggested_effort=body.suggested_effort,
            created_at=body.created_at or now_epoch(),
            created_branch=body.created_branch,
            created_head=body.created_head,
            created_dirty=body.created_dirty,
            created_ahead=body.created_ahead,
            parent_handoff_id=body.parent_handoff_id,
            parent_outcome=body.parent_outcome,
            kind=body.kind,
        )
        # Journal before inserting, so a handoff is recoverable from the moment
        # it is acknowledged. A journal failure must not cost the user the
        # prompt, so it is reported rather than raised.
        journaled = True
        try:
            spool.journal(h, cfg.spool_dir)
        except Exception:  # noqa: BLE001
            log.exception("failed to journal handoff %r", h.id)
            journaled = False
        # Resolve through the alias table, then upsert: a handoff may arrive from
        # a project that was never indexed, or from an old ~/Documents path.
        project_id = resolve_project(store, h.project_path)
        # `ingest_handoff`, not `create_handoff`: un-archiving the project is
        # part of accepting a handoff, and the spool's drain and rebuild reach
        # the same code so an offline capture behaves identically.
        store.ingest_handoff(h, project_id)
        notify()
        return {"id": h.id, "project_id": project_id, "journaled": journaled}

    @router.get("/api/handoff")
    def get_handoff_by_path(project_path: str):
        """Lookup by path, for `bridge next`, which knows a cwd and not an id.

        Declared as a separate collection route rather than a `/{project_id}`
        variant, because a non-numeric segment there would 422 instead of
        resolving. Unlike POST this never upserts: a read must not bring a
        project row into existence.
        """
        canonical = store.alias_map().get(project_path, project_path)
        project = store.project_by_path(canonical)
        if project is None:
            return Response(status_code=204)
        row = store.queued_handoff(project["id"])
        if row is None:
            return Response(status_code=204)
        return dict(row)

    @router.get("/api/handoff/{project_id}")
    def get_handoff(project_id: int):
        row = store.queued_handoff(project_id)
        if row is None:
            return Response(status_code=204)
        return dict(row)

    @router.get("/api/handoffs")
    def list_handoffs_by_path(project_path: str):
        """Every queued handoff for a project, for the panel's stacked view.
        Returns [] (not 204) for an unknown or empty project, so the client
        renders 'nothing queued' without special-casing a no-content status."""
        canonical = store.alias_map().get(project_path, project_path)
        project = store.project_by_path(canonical)
        if project is None:
            return []
        return [dict(r) for r in store.queued_handoffs(project["id"])]

    @router.get("/api/handoffs/{project_id}")
    def list_handoffs(project_id: int):
        return [dict(r) for r in store.queued_handoffs(project_id)]

    @router.get("/api/origin")
    def get_origin(session_id: str):
        """The handoff a session came from, for `bridge origin`.

        A session launched from a handoff receives that handoff's TEXT as its
        opening message and nothing else -- no id, no provenance. Without this
        it cannot report back on the thing it was asked to do, because it does
        not know which record to report against.

        204 rather than 404 for "this session did not come from a handoff",
        which is the ordinary case: most sessions are started by hand.
        """
        row = store.handoff_for_session(session_id)
        if row is None:
            return Response(status_code=204)
        return dict(row)

    @router.patch("/api/handoff/{handoff_id}")
    def patch_handoff(handoff_id: str, body: HandoffPatch):
        """Edit the queued prompt, change the status, or both.

        Each change is journalled *before* the row is written, exactly as the
        launcher journals consumption: the journal is what survives
        `rm ~/.bridge/bridge.db`, so it must never lag the database it rebuilds.
        A journal failure therefore surfaces with the row untouched, rather than
        leaving a saved edit the journal has never heard of.
        """
        row = store.get_handoff(handoff_id)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown handoff")
        # Only a queued handoff is editable at all -- the same "no longer
        # pending" rule `patch_schedule` applies, and for the same reason.
        # Without it a consumed, dismissed or superseded row could be set back
        # to `queued` and re-launched, replaying a prompt the user already ran,
        # and its text could be rewritten after the fact so the card no longer
        # matches what any launch actually did. `launching` is excluded too: a
        # spawn is mid-flight and `revert_claimed_handoff` owns that row.
        if row["status"] != "queued":
            raise HTTPException(
                status_code=409,
                detail=f"handoff is {row['status']}, not queued; "
                       "only a queued handoff can be edited",
            )

        if body.next_prompt is not None or body.kind is not None:
            project = store.get_project(row["project_id"])
            # This record REPLACES the creation record -- same `<id>.json` -- so
            # it is built from every column the row shares with `Handoff`, not a
            # hand-picked list. A list is what forgot the fingerprint, thread and
            # kind once they were added, and the rebuild then lost all three.
            # ONE journal for a combined `{next_prompt, kind}` body: two
            # sequential journals would let the second overwrite the first's
            # edit in the replaced record, and the rebuild would resurrect
            # whichever edit lost. The overrides below carry BOTH edits when
            # both are present, and the untouched column when only one is.
            carried = {k: row[k] for k in row.keys() if k in _HANDOFF_FIELDS}
            spool.journal(
                Handoff(**carried | {"project_path": project["path"],
                                     "next_prompt": (body.next_prompt
                                                     if body.next_prompt is not None
                                                     else row["next_prompt"]),
                                     "kind": (body.kind if body.kind is not None
                                              else row["kind"])}),
                cfg.spool_dir,
            )
            # Status untouched: editing a queued prompt leaves it queued. The
            # exact bytes each launch ran are kept separately in
            # `launches.prompt`, so an edit cannot erase what actually ran.
            if body.next_prompt is not None:
                store.update_handoff_prompt(handoff_id, body.next_prompt)
            if body.kind is not None:
                store.update_handoff_kind(handoff_id, body.kind)

        if body.status is not None:
            spool.journal_status(handoff_id, body.status, now_epoch(), cfg.spool_dir)
            store.set_handoff_status(handoff_id, body.status)

        notify()
        return dict(store.get_handoff(handoff_id))

    @router.post("/api/launch")
    def post_launch(body: LaunchIn):
        """Spawn one session. A failed *launch* is a 200, not an HTTP error.

        The boundary is whether a `launches` row exists yet:

        * Nothing recorded — an unknown mode, a NUL or oversize prompt, neither
          a prompt nor a handoff_id — is a `422`. Nothing happened, there is no
          launch id or outcome to report, and a `200 {outcome: 'failed'}` would
          describe a launch the database does not have.
        * A row exists and the *spawn* failed: `200`, `outcome='failed'`, and a
          non-empty `error`. The panel needs the error text and the prompt in the
          same response to show one and copy the other, and a 500 gives it
          neither. The handoff stays queued, so nothing is lost.
        """
        # Canonicalising the project path is needed for the title default
        # below, matching `GET /api/handoff`'s alias resolution; the launch
        # itself canonicalises again through the same alias table, inside
        # `launch()`.
        canonical = store.alias_map().get(body.project_path, body.project_path)

        prompt, handoff_id = body.prompt, body.handoff_id
        if prompt is None and handoff_id is None:
            # A project may have several queued handoffs; grabbing one at
            # random would fire whichever happened to be newest instead of
            # the one the caller meant, so the target must be explicit.
            raise HTTPException(
                status_code=422,
                detail="supply a prompt or a handoff_id; a project may have "
                       "several queued handoffs and the target must be explicit",
            )

        # Fetched once and reused below for both the prompt (when the caller
        # sent a handoff_id but no prompt) and the launch title, so an explicit
        # handoff_id doesn't hit the store twice for the same row. Passing the
        # id on to `fire` is what gets it consumed and journalled, and only on
        # success — `launch()` leaves it queued when the spawn fails.
        handoff = store.get_handoff(handoff_id) if handoff_id else None
        if handoff_id and handoff is None:
            # `launches.handoff_id` has a foreign key, so an id the client made
            # up would otherwise surface as an IntegrityError traceback from
            # `launch()`.
            raise HTTPException(status_code=404, detail="unknown handoff")
        if prompt is None:
            prompt = handoff["next_prompt"]
        if handoff is not None:
            # Read from the cache the card build already wrote, never a fresh
            # probe: a launch must not block on `git` in a repo that is slow or
            # gone, and a cache miss simply means no preamble. Applied even when
            # the caller sent its own prompt bytes, because an edited prompt is
            # still this handoff's prompt and its premise has moved just the same.
            cached = store.get_git_cache(handoff["project_id"])
            moved = drift.compare(handoff, cached[0] if cached else None)
            if moved:
                prompt = drift.preamble(moved) + prompt
        title = body.title or launcher.default_title(
            handoff["summary"] if handoff else None, display_name(canonical)
        )
        try:
            result = fire(
                store, cfg,
                project_path=body.project_path,
                prompt=prompt,
                mode=body.mode,
                model=body.model,
                effort=body.effort,
                permission_mode=body.permission_mode,
                title=title,
                handoff_id=handoff_id,
                launch_fn=launch_fn,
            )
        except launcher.LaunchError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        notify()
        return {
            "launch_id": result.launch_id,
            "outcome": result.outcome,
            "session_id": result.session_id,
            "short_id": result.short_id,
            "error": result.error,
            "note": result.note,
            "handoff_id": handoff_id,
            # Echoed so a client that never sent the prompt — `bridge launch`, or
            # a card rendered before someone else edited it — can still put the
            # right bytes on the clipboard when the launch fails.
            "prompt": prompt,
            # `exec` mode only; None for every mode that spawns. This is the
            # argv `bridge resume` execs in the caller's own terminal, so the
            # panel stays the single authority on how a session is constructed
            # even though it is not the process that starts this one.
            "argv": result.argv,
        }

    return router
