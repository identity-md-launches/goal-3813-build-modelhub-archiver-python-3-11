"""Every offline acceptance scenario again, with the production SubprocessRunner.

Each class runs the unchanged scenario tests (every checkpoint, the four caps,
denylist/takedown, licence refusal, wrong CID with no registry write, retention and
cleanup, unchanged skip, new-revision parent, pending receipts, output redaction and
the labelled diagnostic regression) while the CLI's answers travel as JSON stdout
through ``SubprocessRunner`` and a fake spawn.
"""

from __future__ import annotations

import tests.scenarios.test_budgets as budgets
import tests.scenarios.test_operations as operations
import tests.scenarios.test_output as output
import tests.scenarios.test_policies as policies
import tests.scenarios.test_resume as resume
import tests.scenarios.test_revisions as revisions

from tests.release.support import SubprocessTranscriptCase


class RunnerResumeAfterCrash(SubprocessTranscriptCase, resume.ResumeAfterCrashScenarios):
    pass


class RunnerDailyBytesBudget(SubprocessTranscriptCase, budgets.DailyBytesBudgetScenarios):
    pass


class RunnerMonthlyUsdfcBudget(SubprocessTranscriptCase, budgets.MonthlyUsdfcBudgetScenarios):
    pass


class RunnerDailyGasBudget(SubprocessTranscriptCase, budgets.DailyGasBudgetScenarios):
    pass


class RunnerDiskHighWaterBudget(SubprocessTranscriptCase, budgets.DiskHighWaterBudgetScenarios):
    pass


class RunnerDefaultPlanMode(SubprocessTranscriptCase, operations.DefaultPlanModeScenarios):
    pass


class RunnerLocalFileRetention(SubprocessTranscriptCase, operations.LocalFileRetentionScenarios):
    pass


class RunnerStatusRetryReport(SubprocessTranscriptCase, operations.StatusRetryReportScenarios):
    pass


class RunnerOutputRedaction(SubprocessTranscriptCase, output.OutputRedactionScenarios):
    pass


class RunnerDenylistAndTakedown(SubprocessTranscriptCase, policies.DenylistAndTakedownScenarios):
    pass


class RunnerPinCidVerification(SubprocessTranscriptCase, policies.PinCidVerificationScenarios):
    pass


class RunnerRevisionLineage(SubprocessTranscriptCase, policies.RevisionLineageScenarios):
    pass


class RunnerLicenceRefusal(SubprocessTranscriptCase, policies.LicenceRefusalScenarios):
    pass


class RunnerTerminalRows(SubprocessTranscriptCase, revisions.TerminalRowsSurviveDiscoveryErrors):
    pass


class RunnerSlugDrift(SubprocessTranscriptCase, revisions.SlugDriftScenarios):
    pass


class RunnerDownloadOutcome(SubprocessTranscriptCase, revisions.DownloadOutcomeScenarios):
    pass


class RunnerResumeAdmission(SubprocessTranscriptCase, revisions.ResumeAdmissionScenarios):
    pass
