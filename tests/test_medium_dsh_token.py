"""R9 pilot token exception and approval desktop boundaries with controlled tokens."""
from dataclasses import replace
import unittest

from test_approval import APPROVER_SID, DshApprovalPolicyTests as _Fixture, HOST_SID
from trisession.admin_auth import BUILTIN_ADMINS_SID
from trisession.approval import require_approver, require_medium_dsh
from trisession.core import DomainError, Service

# Import the fixture module through a factory, without duplicating its test discovery.
token = _Fixture.token
del _Fixture
DSH = replace(token(HOST_SID), session_id=7, admin_group_present=True,
              admin_group_deny_only=True, admin_group_enabled=False)


class MediumDshTokenTests(unittest.TestCase):
    def test_exact_group_attributes_and_provenance(self):
        require_medium_dsh(DSH, HOST_SID, 7)
        for change in (
            {"user_sid": APPROVER_SID}, {"elevated": True}, {"identity_complete": False},
            {"integrity_level": "Low"}, {"integrity_level": "High"}, {"session_id": 8},
            {"session_id": None}, {"admin_group_present": False}, {"admin_group_deny_only": False},
            {"admin_group_enabled": True}, {"is_admin": True}, {"group_sids": (BUILTIN_ADMINS_SID,)},
            {"source": "windows_process_token"},
        ):
            with self.subTest(change=change):
                with self.assertRaisesRegex(DomainError, "拒绝专用"):
                    require_medium_dsh(replace(DSH, **change), HOST_SID, 7)

    def test_other_windows_login_session_is_required_to_approve(self):
        approver = token(APPROVER_SID)
        require_approver(replace(approver, session_id=8), APPROVER_SID, 7)
        for caller in (approver, replace(approver, session_id=0), replace(approver, session_id=7), DSH):
            with self.subTest(caller=caller):
                with self.assertRaises(DomainError):
                    require_approver(caller, APPROVER_SID, 7)

    def test_pilot_shared_pipe_refuses_missing_identity_and_elevated_dsh_admin_routes(self):
        service = object.__new__(Service)
        service._medium_dsh_sid = HOST_SID
        service._medium_dsh_session = 7
        service.source = "real"
        for caller in (None, replace(DSH, identity_complete=False), replace(DSH, user_sid=""),
                       replace(DSH, source="windows_process_token")):
            for op in ("claim_mcp_task", "approval_decide", "enroll", "poll", "dispatch"):
                self.assertEqual(service.handle_coordinator_pipe_request({"op": op}, caller)["code"],
                                 "approval_os_identity_required")
        for caller in (DSH, replace(DSH, elevated=True, is_admin=True, integrity_level="High")):
            for op in ("status", "approval_pending", "approval_decide", "approval_register",
                       "enroll", "rotate", "revoke", "recover", "poll", "dispatch", "accept_task"):
                self.assertEqual(service.handle_coordinator_pipe_request({"op": op}, caller)["code"],
                                 "approval_dsh_scope_denied")
