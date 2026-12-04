from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.db import DatabaseError, transaction
from django.test import Client, SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from medicafe_v1.archival.adapter import (
    MAX_PROJECTION_BYTES, ArchiveEvidence, ArchiveTransportResult,
    FrozenArchiveProjection, LoopbackArchiveAdapter,
)
from medicafe_v1.archival.commands import (
    capture_archive_projection, queue_archive_batch, retry_archive_item,
)
from medicafe_v1.archival.models import (
    ArchiveAttemptOutcome, ArchiveBatchItem, ArchiveProjection,
    ArchiveReadbackObservation, ArchiveWork,
)
from medicafe_v1.archival.queries import (
    archive_batch_status, archive_current_lag, archive_item_status,
)
from medicafe_v1.archival.worker import reconcile_archive_item, run_archive_worker_once
from medicafe_v1.outcomes.commands import accept_lifecycle
from medicafe_v1.sources.domain import CommandError
from tests.helpers.workflow_boundary_contract import assert_archive_boundary

from .base import F4TransactionTestCase


class MemoryArchiveAdapter:
    timeout = 0.1

    def __init__(self, *, readback=True):
        self.readback_enabled = readback
        self.rows = {}

    def validate_configuration(self, receiver_id, receiver_version):
        return None

    def send(self, frozen):
        existing = self.rows.get(frozen.projection_id)
        if existing and existing.payload != frozen.payload:
            return ArchiveTransportResult("rejected", "archive_target_conflict")
        if existing is None:
            self.rows[frozen.projection_id] = frozen
        return ArchiveTransportResult("accepted", "archive_target_response")

    def readback(self, frozen):
        if not self.readback_enabled:
            return None
        stored = self.rows.get(frozen.projection_id)
        if stored is None:
            return None
        return ArchiveEvidence(
            "synthetic-archive", "v1", f"archive-{stored.projection_id}",
            stored.organization_id, stored.encounter_id, stored.projection_id,
            stored.projection_version, stored.attempt_id,
            stored.projection_digest, stored.byte_length, stored.payload,
            timezone.now().isoformat(),
        )


class WrongProjectionReadbackAdapter(MemoryArchiveAdapter):
    def __init__(self, wrong_projection_id):
        super().__init__(readback=True)
        self.wrong_projection_id = str(wrong_projection_id)

    def readback(self, frozen):
        wrong = self.rows[self.wrong_projection_id]
        return ArchiveEvidence(
            "synthetic-archive", "v1", f"archive-{wrong.projection_id}",
            wrong.organization_id, wrong.encounter_id, wrong.projection_id,
            wrong.projection_version, wrong.attempt_id,
            wrong.projection_digest, wrong.byte_length, wrong.payload,
            timezone.now().isoformat(),
        )


class ArchiveAdapterTests(SimpleTestCase):
    def test_json_response_size_distinguishes_exact_limit_from_overflow(self):
        frozen = FrozenArchiveProjection(
            str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), 1,
            str(uuid.uuid4()), "synthetic-archive", "v1",
            hashlib.sha256(b"{}").hexdigest(), 2, b"{}",
        )
        adapter = LoopbackArchiveAdapter(
            timeout=0.1, endpoint="http://127.0.0.1:8875/v1",
        )
        sent = b'{"status":"stored"}'
        observed = json.dumps({
            "receiver_id": frozen.receiver_id, "receiver_version": frozen.receiver_version,
            "target_receipt_id": "synthetic-archive-receipt",
            "organization_id": frozen.organization_id, "encounter_id": frozen.encounter_id,
            "projection_id": frozen.projection_id, "projection_version": frozen.projection_version,
            "reported_attempt_id": frozen.attempt_id,
            "projection_digest": frozen.projection_digest, "byte_length": frozen.byte_length,
            "received_bytes_b64": "e30=", "observed_at": "2026-01-01T00:00:00Z",
        }).encode("utf-8")
        response_limit = ((MAX_PROJECTION_BYTES + 2) // 3) * 4 + 8192
        send_at_limit = sent.ljust(response_limit, b" ")
        read_at_limit = observed.ljust(response_limit, b" ")
        with patch.object(adapter.opener, "open", return_value=BytesIO(send_at_limit)):
            self.assertEqual(adapter.send(frozen).status, "accepted")
        with patch.object(adapter.opener, "open", return_value=BytesIO(send_at_limit + b" ")):
            self.assertEqual(
                adapter.send(frozen),
                ArchiveTransportResult("unknown", "archive_response_invalid"),
            )
        with patch.object(adapter.opener, "open", return_value=BytesIO(read_at_limit)):
            self.assertEqual(adapter.readback(frozen).received_bytes, b"{}")
        with patch.object(adapter.opener, "open", return_value=BytesIO(read_at_limit + b" ")):
            with self.assertRaisesMessage(CommandError, "archive_readback_invalid"):
                adapter.readback(frozen)

    def test_non_string_send_status_is_bounded_unknown(self):
        frozen = FrozenArchiveProjection(
            str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), 1,
            str(uuid.uuid4()), "synthetic-archive", "v1", "a" * 64, 2, b"{}",
        )
        adapter = LoopbackArchiveAdapter(
            timeout=0.1, endpoint="http://127.0.0.1:8875/v1",
        )
        for malformed in ([], {}):
            with self.subTest(status=malformed), patch.object(
                adapter.opener, "open"
            ) as opened, patch.object(
                adapter, "_decode", return_value={"status": malformed}
            ):
                opened.return_value.__enter__.return_value = object()
                result = adapter.send(frozen)
                self.assertEqual(result.status, "unknown")
                self.assertEqual(result.reason, "archive_response_invalid")


class ArchiveFoundationTests(F4TransactionTestCase):
    def capture(self):
        _revision, intent, _observation, _result = self.delivered_claim()
        return capture_archive_projection(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), encounter_id=intent.claim_revision.encounter_id,
            expected_projection_id=None,
        )

    def test_capture_replays_same_fingerprint_without_new_version(self):
        first = self.capture()
        second = capture_archive_projection(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(),
            encounter_id=ArchiveProjection.objects.get(id=first.projection_id).encounter_id,
            expected_projection_id=first.projection_id,
        )

        self.assertEqual(first.reason_code, "archive_projection_captured")
        self.assertEqual(second.reason_code, "archive_projection_unchanged")
        self.assertEqual(second.projection_id, first.projection_id)
        self.assertEqual(ArchiveProjection.objects.count(), 1)

    def test_worker_confirms_only_independent_exact_item_readback(self):
        captured = self.capture()
        queued = queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[captured.projection_id],
        )
        adapter = MemoryArchiveAdapter()

        result = run_archive_worker_once(
            worker_id="archive-exact", lease_seconds=2, adapter=adapter
        )

        self.assertEqual(result.reason_code, "archive_item_confirmed")
        status = archive_item_status(
            actor=self.alpha_user, organization_id=self.alpha.id,
            projection_id=captured.projection_id,
        )
        self.assertEqual(status.state, "historically_confirmed")
        batch = archive_batch_status(
            actor=self.alpha_user, organization_id=self.alpha.id,
            batch_id=queued.batch_id,
        )
        self.assertEqual([item.state for item in batch], ["historically_confirmed"])
        assert_archive_boundary(
            self, projection=ArchiveProjection.objects.get(id=captured.projection_id),
            expected_attempts=1, expected_confirmed=True,
        )

    def test_send_success_without_readback_remains_unknown_and_retries_bounded(self):
        captured = self.capture()
        queued = queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[captured.projection_id],
        )
        adapter = MemoryArchiveAdapter(readback=False)

        results = [run_archive_worker_once(
            worker_id=f"archive-unknown-{index}", lease_seconds=2, adapter=adapter
        ) for index in range(3)]

        self.assertEqual(
            [item.reason_code for item in results],
            ["archive_retry_pending", "archive_retry_pending", "archive_not_observed"],
        )
        item = ArchiveBatchItem.objects.get(batch_id=queued.batch_id)
        self.assertEqual(item.work.attempts.count(), 3)
        self.assertEqual(
            item.work.attempts.filter(outcome__kind=ArchiveAttemptOutcome.UNKNOWN).count(), 3
        )
        status = archive_item_status(
            actor=self.alpha_user, organization_id=self.alpha.id,
            projection_id=captured.projection_id,
        )
        self.assertEqual(status.state, "unknown_possible_write")
        assert_archive_boundary(
            self, projection=item.projection, expected_attempts=3,
            expected_confirmed=False,
        )

    def test_retry_coalesces_pending_automatic_authorization(self):
        captured = self.capture()
        queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[captured.projection_id],
        )
        adapter = MemoryArchiveAdapter(readback=False)
        first = run_archive_worker_once(
            worker_id="archive-auto-unknown", lease_seconds=2, adapter=adapter,
        )
        work = ArchiveWork.objects.get(projection_id=captured.projection_id)
        authorization_id = work.scheduled_authorization_id

        retry = retry_archive_item(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_id=captured.projection_id,
            expected_attempt_id=first.attempt_id,
        )

        work.refresh_from_db()
        self.assertEqual(retry.reason_code, "archive_retry_already_scheduled")
        self.assertEqual(retry.authorization_id, authorization_id)
        self.assertEqual(work.scheduled_authorization_id, authorization_id)
        self.assertEqual(work.state, ArchiveWork.STATE_PENDING)

    def test_retry_preserves_original_reported_attempt_after_replayed_target_write(self):
        captured = self.capture()
        queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[captured.projection_id],
        )
        adapter = MemoryArchiveAdapter(readback=False)
        first = run_archive_worker_once(
            worker_id="archive-original-write", lease_seconds=2, adapter=adapter,
        )
        adapter.readback_enabled = True

        second = run_archive_worker_once(
            worker_id="archive-replayed-write", lease_seconds=2, adapter=adapter,
        )

        observation = ArchiveReadbackObservation.objects.get(id=second.observation_id)
        self.assertEqual(second.reason_code, "archive_item_confirmed")
        self.assertEqual(observation.source_attempt_id, second.attempt_id)
        self.assertEqual(observation.reported_attempt_id, first.attempt_id)

    def test_manual_one_attempt_grant_cannot_restart_automatic_budget(self):
        captured = self.capture()
        queue_archive_batch(
            actor=self.alpha_user,
            organization_id=self.alpha.id,
            request_id=uuid.uuid4(),
            projection_ids=[captured.projection_id],
        )
        adapter = MemoryArchiveAdapter(readback=False)
        initial = [run_archive_worker_once(
            worker_id=f"archive-initial-budget-{index}",
            lease_seconds=2,
            adapter=adapter,
        ) for index in range(3)]
        self.assertEqual(initial[-1].reason_code, "archive_not_observed")
        retry = retry_archive_item(
            actor=self.alpha_user,
            organization_id=self.alpha.id,
            request_id=uuid.uuid4(),
            projection_id=captured.projection_id,
            expected_attempt_id=initial[-1].attempt_id,
        )
        self.assertEqual(retry.reason_code, "archive_retry_scheduled")

        manual = run_archive_worker_once(
            worker_id="archive-manual-budget",
            lease_seconds=2,
            adapter=adapter,
        )
        no_fifth = run_archive_worker_once(
            worker_id="archive-no-fifth-attempt",
            lease_seconds=2,
            adapter=adapter,
        )

        work = ArchiveWork.objects.get(projection_id=captured.projection_id)
        self.assertEqual(manual.reason_code, "archive_not_observed")
        self.assertEqual(no_fifth.reason_code, "no_archive_work")
        self.assertEqual(work.attempts.count(), 4)
        self.assertEqual(work.scheduled_authorization.kind, "manual_retry")
        self.assertEqual(work.scheduled_authorization.allowed_attempts, 1)
        self.assertEqual(work.scheduled_authorization.attempts.count(), 1)
        self.assertEqual(work.state, ArchiveWork.STATE_FINISHED)
        self.assertEqual(archive_item_status(
            actor=self.alpha_user,
            organization_id=self.alpha.id,
            projection_id=captured.projection_id,
        ).state, "unknown_possible_write")

    def test_independent_confirmation_prevents_retry_of_immutable_unknown(self):
        captured = self.capture()
        queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[captured.projection_id],
        )
        adapter = MemoryArchiveAdapter(readback=False)
        results = [run_archive_worker_once(
            worker_id=f"archive-late-{index}", lease_seconds=2, adapter=adapter,
        ) for index in range(3)]
        adapter.readback_enabled = True
        reconciled = reconcile_archive_item(
            actor=self.alpha_user, organization_id=self.alpha.id,
            projection_id=captured.projection_id, adapter=adapter,
        )
        latest = results[-1]

        self.assertEqual(reconciled.reason_code, "archive_item_confirmed")
        with self.assertRaisesMessage(CommandError, "archive_retry_not_allowed"):
            retry_archive_item(
                actor=self.alpha_user, organization_id=self.alpha.id,
                request_id=uuid.uuid4(), projection_id=captured.projection_id,
                expected_attempt_id=latest.attempt_id,
            )

    def test_wrong_projection_readback_cannot_confirm_item_with_existing_unknown(self):
        first = self.capture()
        queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[first.projection_id],
        )
        seed = MemoryArchiveAdapter(readback=False)
        for index in range(3):
            run_archive_worker_once(
                worker_id=f"archive-first-{index}", lease_seconds=2, adapter=seed,
            )
        seed.readback_enabled = True
        reconcile_archive_item(
            actor=self.alpha_user, organization_id=self.alpha.id,
            projection_id=first.projection_id, adapter=seed,
        )

        second = self.capture()
        queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[second.projection_id],
        )
        wrong = WrongProjectionReadbackAdapter(first.projection_id)
        wrong.rows.update(seed.rows)
        result = run_archive_worker_once(
            worker_id="archive-wrong-item", lease_seconds=2, adapter=wrong,
        )

        self.assertEqual(result.reason_code, "archive_evidence_conflict")
        self.assertEqual(archive_item_status(
            actor=self.alpha_user, organization_id=self.alpha.id,
            projection_id=second.projection_id,
        ).state, "evidence_conflict")
        self.assertFalse(ArchiveAttemptOutcome.objects.filter(
            attempt__projection_id=second.projection_id,
            kind=ArchiveAttemptOutcome.TARGET_CONFIRMED,
        ).exists())

    def test_current_lag_uses_coherent_owner_snapshot(self):
        _revision, intent, observation, _result = self.delivered_claim()
        captured = capture_archive_projection(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), encounter_id=intent.claim_revision.encounter_id,
            expected_projection_id=None,
        )
        current = archive_current_lag(
            actor=self.alpha_user, organization_id=self.alpha.id,
            encounter_id=intent.claim_revision.encounter_id,
        )
        _delivery, candidate = self.admit_inbound(
            kind="lifecycle", intent=intent, observation=observation,
        )
        accept_lifecycle(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), candidate_id=candidate.candidate_id,
            artifact_store=self.store,
        )
        lagged = archive_current_lag(
            actor=self.alpha_user, organization_id=self.alpha.id,
            encounter_id=intent.claim_revision.encounter_id,
        )

        self.assertEqual(current.state, "projection_lag")
        self.assertEqual(current.capture_state, "current_capture")
        self.assertIsNone(current.confirmed_projection_id)
        self.assertEqual(current.head_projection_id, captured.projection_id)
        self.assertEqual(lagged.state, "projection_lag")
        self.assertEqual(lagged.capture_state, "capture_lag")

    def test_encounter_archive_custody_waits_for_exact_current_readback(self):
        revision, intent, observation, _result = self.delivered_claim()
        scope = {"actor": self.alpha_user, "organization_id": self.alpha.id}
        capture_scope = {**scope, "encounter_id": revision.encounter_id}
        client = Client()
        client.force_login(self.alpha_user)
        url = reverse("archive_encounter", kwargs={
            "organization_id": self.alpha.id, "encounter_id": revision.encounter_id,
        })

        empty = client.get(url)
        self.assertContains(empty, "No projection has been captured.")
        self.assertContains(empty, "No independently confirmed projection.")
        self.assertEqual(empty.context["lag"].state, "not_captured")

        first = capture_archive_projection(
            **capture_scope, request_id=uuid.uuid4(), expected_projection_id=None,
        )
        queue_archive_batch(**scope, request_id=uuid.uuid4(), projection_ids=[first.projection_id])
        adapter = MemoryArchiveAdapter()
        run_archive_worker_once(worker_id="archive-custody-v1", adapter=adapter)
        assert_archive_boundary(
            self, projection=ArchiveProjection.objects.get(id=first.projection_id),
            expected_attempts=1, expected_confirmed=True,
        )
        self.assertContains(client.get(url), "Current records match the last confirmed projection.")

        _delivery, candidate = self.admit_inbound(
            kind="lifecycle", intent=intent, observation=observation,
        )
        accept_lifecycle(
            **scope, request_id=uuid.uuid4(), candidate_id=candidate.candidate_id,
            artifact_store=self.store,
        )
        stale = client.get(url)
        self.assertContains(stale, "Current records have changed since the latest capture.")
        self.assertEqual(stale.context["lag"].state, "projection_lag")

        second = capture_archive_projection(
            **capture_scope, request_id=uuid.uuid4(), expected_projection_id=first.projection_id,
        )
        captured = client.get(url)
        self.assertContains(captured, "Latest capture matches current records.")
        self.assertContains(captured, "Archive confirmation lags current records.")
        self.assertContains(captured, "not_queued")
        self.assertEqual(captured.context["lag"].state, "projection_lag")
        self.assertEqual(captured.context["lag"].head_projection_id, second.projection_id)
        self.assertEqual(captured.context["lag"].confirmed_projection_id, first.projection_id)

        queue_archive_batch(**scope, request_id=uuid.uuid4(), projection_ids=[second.projection_id])
        self.assertContains(client.get(url), "pending_execution")
        with patch.object(
            adapter, "validate_configuration", side_effect=CommandError("archive_config_invalid"),
        ):
            failed = run_archive_worker_once(worker_id="archive-custody-failed", adapter=adapter)
        failed_page = client.get(url)
        self.assertContains(failed_page, "failed_execution")
        self.assertContains(failed_page, "archive_config_invalid")
        self.assertEqual(failed_page.context["lag"].state, "projection_lag")
        self.assertEqual(failed_page.context["lag"].confirmed_projection_id, first.projection_id)

        retry_archive_item(
            **scope, request_id=uuid.uuid4(), projection_id=second.projection_id,
            expected_attempt_id=failed.attempt_id,
        )
        adapter.readback_enabled = False
        unknown = run_archive_worker_once(worker_id="archive-custody-unknown", adapter=adapter)
        assert_archive_boundary(
            self, projection=ArchiveProjection.objects.get(id=second.projection_id),
            expected_attempts=2, expected_confirmed=False,
        )
        uncertain = client.get(url)
        self.assertContains(uncertain, "unknown_possible_write")
        self.assertEqual(uncertain.context["lag"].state, "projection_lag")
        self.assertEqual(uncertain.context["lag"].confirmed_projection_id, first.projection_id)

        adapter.readback_enabled = True
        reconcile_archive_item(**scope, projection_id=second.projection_id, adapter=adapter)
        assert_archive_boundary(
            self, projection=ArchiveProjection.objects.get(id=second.projection_id),
            expected_attempts=2, expected_confirmed=True,
        )
        confirmed = client.get(url)
        self.assertContains(confirmed, "Current records match the last confirmed projection.")
        self.assertEqual(confirmed.context["lag"].state, "current_projection")
        self.assertEqual(confirmed.context["lag"].confirmed_projection_id, second.projection_id)
        self.assertEqual(confirmed.context["lag"].confirmed_version, 2)
        self.assertEqual(
            ArchiveAttemptOutcome.objects.get(attempt_id=unknown.attempt_id).kind,
            ArchiveAttemptOutcome.UNKNOWN,
        )

    def test_reconcile_conflict_preserves_prior_archive_confirmation(self):
        revision, intent, observation, _result = self.delivered_claim()
        scope = {"actor": self.alpha_user, "organization_id": self.alpha.id}
        capture_scope = {**scope, "encounter_id": revision.encounter_id}
        captured = capture_archive_projection(
            **capture_scope, request_id=uuid.uuid4(), expected_projection_id=None,
        )
        projection = ArchiveProjection.objects.get(id=captured.projection_id)
        queue_archive_batch(**scope, request_id=uuid.uuid4(), projection_ids=[projection.id])
        adapter = MemoryArchiveAdapter()
        initial = run_archive_worker_once(
            worker_id="archive-confirmed-before-conflict", adapter=adapter,
        )
        self.assertEqual(initial.reason_code, "archive_item_confirmed")
        assert_archive_boundary(
            self, projection=projection, expected_attempts=1, expected_confirmed=True,
        )
        outcome = ArchiveAttemptOutcome.objects.get(attempt_id=initial.attempt_id)
        verified_id = outcome.readback_observation_id

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.alpha_user)
        encounter_url = reverse("archive_encounter", args=[self.alpha.id, revision.encounter_id])
        projection_url = reverse("archive_projection_detail", args=[self.alpha.id, projection.id])
        before = client.get(encounter_url)
        self.assertEqual(before.context["lag"].confirmed_projection_id, projection.id)
        self.assertEqual(client.get(projection_url).status_code, 200)
        exact = adapter.readback(adapter.rows[str(projection.id)])
        wrong = replace(
            exact, projection_version=projection.version + 1,
            target_receipt_id="synthetic-mismatched-version",
        )
        with patch.object(adapter, "readback", return_value=wrong), patch(
            "medicafe_v1.archival.worker.LoopbackArchiveAdapter", return_value=adapter,
        ):
            reconciled = client.post(projection_url, {
                "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
                "action": "reconcile", "reconcile-target_id": str(projection.id),
            })
        self.assertRedirects(reconciled, projection_url, fetch_redirect_response=False)
        outcome.refresh_from_db()
        self.assertEqual(outcome.kind, ArchiveAttemptOutcome.TARGET_CONFIRMED)
        self.assertEqual(outcome.readback_observation_id, verified_id)
        self.assertTrue(projection.readback_observations.filter(
            id=verified_id, observed_state=ArchiveReadbackObservation.STATE_VERIFIED,
        ).exists())
        self.assertTrue(projection.readback_observations.filter(
            observed_state=ArchiveReadbackObservation.STATE_CONFLICT,
            conflict_reason="archive_binding_mismatch",
        ).exists())

        after = client.get(encounter_url)
        self.assertEqual(after.context["lag"].state, "projection_lag")
        self.assertEqual(after.context["lag"].confirmed_projection_id, projection.id)
        self.assertContains(after, "Last independently confirmed projection")
        self.assertContains(after, "Readback evidence for the confirmed version contains a conflict.")
        self.assertContains(after, "Current archive custody remains unconfirmed.")
        self.assertNotContains(after, "Current records match the last confirmed projection.")
        self.assertContains(after, "evidence_conflict")
        detail = client.get(projection_url)
        self.assertEqual(detail.context["status"].state, "evidence_conflict")
        self.assertEqual(detail.context["status"].confirmed_observation_id, verified_id)
        self.assertContains(detail, "Independent exact readback previously confirmed this projection.")

        _delivery, candidate = self.admit_inbound(
            kind="lifecycle", intent=intent, observation=observation,
        )
        accept_lifecycle(
            **scope, request_id=uuid.uuid4(), candidate_id=candidate.candidate_id,
            artifact_store=self.store,
        )
        newer = capture_archive_projection(
            **capture_scope, request_id=uuid.uuid4(), expected_projection_id=projection.id,
        )
        successor = client.get(encounter_url)
        self.assertEqual(successor.context["lag"].state, "projection_lag")
        self.assertEqual(successor.context["lag"].confirmed_projection_id, projection.id)
        self.assertContains(successor, "not_queued")
        self.assertContains(successor, "Readback evidence for the confirmed version contains a conflict.")

        queue_archive_batch(**scope, request_id=uuid.uuid4(), projection_ids=[newer.projection_id])
        self.assertEqual(client.get(encounter_url).context["lag"].state, "projection_lag")
        result = run_archive_worker_once(worker_id="archive-newer-after-conflict", adapter=adapter)
        self.assertEqual(result.reason_code, "archive_item_confirmed")
        assert_archive_boundary(
            self, projection=ArchiveProjection.objects.get(id=newer.projection_id),
            expected_attempts=1, expected_confirmed=True,
        )
        confirmed = client.get(encounter_url)
        self.assertEqual(confirmed.context["lag"].state, "current_projection")
        self.assertEqual(confirmed.context["lag"].confirmed_projection_id, newer.projection_id)
        self.assertContains(confirmed, "Current records match the last confirmed projection.")
        self.assertNotContains(confirmed, "Readback evidence for the confirmed version contains a conflict.")

    def test_capture_rejects_nested_transaction_before_isolation_change(self):
        _revision, intent, _observation, _result = self.delivered_claim()
        with transaction.atomic():
            with self.assertRaisesMessage(
                CommandError, "archive_snapshot_outer_transaction_forbidden",
            ):
                capture_archive_projection(
                    actor=self.alpha_user, organization_id=self.alpha.id,
                    request_id=uuid.uuid4(),
                    encounter_id=intent.claim_revision.encounter_id,
                    expected_projection_id=None,
                )

    def test_direct_work_lease_requires_fresh_generation(self):
        captured = self.capture()
        queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[captured.projection_id],
        )
        work = ArchiveWork.objects.get(projection_id=captured.projection_id)
        with self.assertRaises(DatabaseError), transaction.atomic():
            ArchiveWork.objects.filter(id=work.id).update(
                state=ArchiveWork.STATE_LEASED,
                lease_owner="forged-worker",
                lease_expires_at=timezone.now() + timedelta(seconds=30),
            )

    def test_terminal_work_cannot_be_revived_without_pending_fresh_fence(self):
        for terminal in (ArchiveWork.STATE_FINISHED, ArchiveWork.STATE_BLOCKED):
            with self.subTest(terminal=terminal):
                captured = self.capture()
                queue_archive_batch(
                    actor=self.alpha_user, organization_id=self.alpha.id,
                    request_id=uuid.uuid4(), projection_ids=[captured.projection_id],
                )
                work = ArchiveWork.objects.get(projection_id=captured.projection_id)
                ArchiveWork.objects.filter(id=work.id).update(
                    state=terminal, blocking_reason=f"synthetic-{terminal}",
                )

                for generation in (
                    work.fencing_generation, work.fencing_generation + 1,
                ):
                    with self.subTest(generation=generation):
                        with self.assertRaises(DatabaseError), transaction.atomic():
                            ArchiveWork.objects.filter(id=work.id).update(
                                state=ArchiveWork.STATE_LEASED,
                                lease_owner="forged-revival",
                                lease_expires_at=timezone.now() + timedelta(seconds=30),
                                fencing_generation=generation,
                            )

    def test_expired_pre_marker_lease_recovers_then_uses_fresh_generation(self):
        class CrashSignal(BaseException):
            pass

        class PreMarkerCrashAdapter(MemoryArchiveAdapter):
            timeout = 0

            def validate_configuration(self, receiver_id, receiver_version):
                raise CrashSignal()

        captured = self.capture()
        queue_archive_batch(
            actor=self.alpha_user, organization_id=self.alpha.id,
            request_id=uuid.uuid4(), projection_ids=[captured.projection_id],
        )
        with self.assertRaises(CrashSignal):
            run_archive_worker_once(
                worker_id="archive-pre-marker-crash", lease_seconds=1,
                adapter=PreMarkerCrashAdapter(),
            )
        work = ArchiveWork.objects.get(projection_id=captured.projection_id)
        self.assertEqual(work.fencing_generation, 1)
        self.assertFalse(work.attempts.exists())
        deadline = time.monotonic() + 2
        while ArchiveWork.objects.get(id=work.id).lease_expires_at > timezone.now():
            if time.monotonic() >= deadline:
                self.fail("archive pre-marker lease did not expire within bounded wait")
            time.sleep(0.02)

        released = run_archive_worker_once(
            worker_id="archive-recovery", lease_seconds=2,
            adapter=MemoryArchiveAdapter(),
        )
        completed = run_archive_worker_once(
            worker_id="archive-replacement", lease_seconds=2,
            adapter=MemoryArchiveAdapter(),
        )

        self.assertEqual(released.reason_code, "archive_lease_released")
        self.assertEqual(completed.reason_code, "archive_item_confirmed")
        attempt = ArchiveAttemptOutcome.objects.get(
            attempt__projection_id=captured.projection_id,
        ).attempt
        self.assertEqual(attempt.fencing_generation, 2)
