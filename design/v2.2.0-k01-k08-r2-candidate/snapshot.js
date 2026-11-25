window.SANYUAN_SAMPLE = {
  "contractVersion": "2.2.0",
  "contractStatus": "candidate-awaiting-dsh-confirmation",
  "synthetic": true,
  "snapshotAt": "2026-11-18T14:32:18+08:00",
  "source": {
    "kind": "synthetic",
    "origin": "offline-fixture",
    "snapshotId": "SNAPSHOT-1",
    "connectedToNativeSessions": false
  },
  "task": {
    "id": "REF-29",
    "round": 1,
    "originator": "codex",
    "updatedAt": "2026-11-18T14:32:18+08:00",
    "title": "原会话任务（标题不展示）",
    "goal": "只读状态投影",
    "stage": {}
  },
  "agents": [
    {
      "sessionRef": "SESSION-1",
      "hostRef": "HOST-1",
      "id": "codex",
      "sessionTitle": "原会话（标题不展示）",
      "name": "Codex",
      "shortName": "C",
      "harness": "codex",
      "role": "任务职责由投影提供",
      "activity": {
        "state": "executing"
      },
      "assignment": {
        "id": "REF-1",
        "currentAttemptId": "REF-2",
        "title": "原会话分支",
        "stage": {},
        "summary": "只读状态投影；原文不展示。",
        "next": "回原应用核对"
      },
      "receipts": [
        {
          "id": "REF-3",
          "attemptId": "REF-2",
          "kind": "progress",
          "time": "2026-11-18T14:32:18+08:00",
          "sourceRef": "SOURCE-1",
          "sourceVerified": true,
          "responseReceiptId": "REF-4",
          "acceptanceId": "REF-5",
          "summary": "回执状态已投影；原文不展示",
          "verification": {},
          "branchBinding": {
            "agentId": "codex",
            "hostRef": "HOST-1",
            "sessionRef": "SESSION-1",
            "attemptId": "REF-2",
            "assignmentId": "REF-1"
          },
          "messageBinding": {
            "messageId": "REF-6",
            "senderAgentId": "dsh",
            "senderHostRef": "HOST-2",
            "senderSessionRef": "SESSION-2",
            "senderAttemptId": "REF-7",
            "senderAssignmentId": "REF-8",
            "recipientAgentId": "kimi",
            "recipientHostRef": "HOST-3",
            "recipientSessionRef": "SESSION-3",
            "recipientAttemptId": "REF-9",
            "assignmentId": "REF-10",
            "dispatchReceiptId": "REF-11",
            "messageDeliveryReceiptId": "REF-12"
          },
          "artifacts": []
        },
        {
          "id": "REF-13",
          "attemptId": "REF-2",
          "kind": "progress",
          "time": "2026-11-18T14:32:10+08:00",
          "summary": "回执状态已投影；原文不展示",
          "verification": {},
          "branchBinding": {
            "agentId": "codex",
            "hostRef": "HOST-1",
            "sessionRef": "SESSION-1",
            "attemptId": "REF-2",
            "assignmentId": "REF-1"
          },
          "messageBinding": {},
          "artifacts": []
        }
      ],
      "acceptances": [],
      "subagents": []
    },
    {
      "sessionRef": "SESSION-2",
      "hostRef": "HOST-2",
      "id": "dsh",
      "sessionTitle": "原会话（标题不展示）",
      "name": "DSH",
      "shortName": "D",
      "harness": "dsh",
      "role": "任务职责由投影提供",
      "activity": {
        "state": "waiting-context"
      },
      "assignment": {
        "id": "REF-8",
        "currentAttemptId": "REF-7",
        "title": "原会话分支",
        "stage": {},
        "summary": "只读状态投影；原文不展示。",
        "next": "回原应用核对"
      },
      "receipts": [
        {
          "id": "REF-14",
          "attemptId": "REF-7",
          "kind": "returned",
          "time": "2026-11-18T14:32:06+08:00",
          "sourceRef": "SOURCE-2",
          "sourceVerified": true,
          "responseReceiptId": "REF-4",
          "summary": "回执状态已投影；原文不展示",
          "verification": {
            "registeredStatus": "verified",
            "currentStatus": "verified",
            "comparisonStatus": "match"
          },
          "branchBinding": {
            "agentId": "dsh",
            "hostRef": "HOST-2",
            "sessionRef": "SESSION-2",
            "attemptId": "REF-7",
            "assignmentId": "REF-8"
          },
          "messageBinding": {
            "messageId": "REF-6",
            "senderAgentId": "dsh",
            "senderHostRef": "HOST-2",
            "senderSessionRef": "SESSION-2",
            "senderAttemptId": "REF-7",
            "senderAssignmentId": "REF-8",
            "recipientAgentId": "kimi",
            "recipientHostRef": "HOST-3",
            "recipientSessionRef": "SESSION-3",
            "recipientAttemptId": "REF-9",
            "assignmentId": "REF-10",
            "dispatchReceiptId": "REF-11",
            "messageDeliveryReceiptId": "REF-12"
          },
          "artifacts": [
            {
              "id": "REF-15",
              "name": "工件（名称不展示）",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            },
            {
              "id": "REF-16",
              "name": "工件（名称不展示）",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            },
            {
              "id": "REF-17",
              "name": "工件（名称不展示）",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            }
          ]
        },
        {
          "id": "REF-18",
          "attemptId": "REF-7",
          "kind": "progress",
          "time": "2026-11-18T14:30:06+08:00",
          "summary": "回执状态已投影；原文不展示",
          "verification": {},
          "branchBinding": {
            "agentId": "dsh",
            "hostRef": "HOST-2",
            "sessionRef": "SESSION-2",
            "attemptId": "REF-7",
            "assignmentId": "REF-8"
          },
          "messageBinding": {},
          "artifacts": []
        },
        {
          "id": "REF-19",
          "attemptId": "REF-7",
          "kind": "returned",
          "time": "2026-11-18T14:27:41+08:00",
          "summary": "回执状态已投影；原文不展示",
          "verification": {
            "registeredStatus": "verified",
            "currentStatus": "verified",
            "comparisonStatus": "match"
          },
          "branchBinding": {
            "agentId": "dsh",
            "hostRef": "HOST-2",
            "sessionRef": "SESSION-2",
            "attemptId": "REF-7",
            "assignmentId": "REF-8"
          },
          "messageBinding": {},
          "artifacts": [
            {
              "id": "REF-15",
              "name": "工件（名称不展示）",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            },
            {
              "id": "REF-16",
              "name": "工件（名称不展示）",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            }
          ]
        }
      ],
      "acceptances": [],
      "subagents": []
    },
    {
      "sessionRef": "SESSION-3",
      "hostRef": "HOST-3",
      "id": "kimi",
      "sessionTitle": "原会话（标题不展示）",
      "name": "Kimi Code",
      "shortName": "K",
      "harness": "kimi-code",
      "role": "任务职责由投影提供",
      "activity": {
        "state": "waiting-context"
      },
      "assignment": {
        "id": "REF-10",
        "currentAttemptId": "REF-9",
        "title": "原会话分支",
        "stage": {},
        "summary": "只读状态投影；原文不展示。",
        "next": "回原应用核对"
      },
      "receipts": [
        {
          "id": "REF-4",
          "attemptId": "REF-9",
          "kind": "returned",
          "time": "2026-11-18T14:31:52+08:00",
          "summary": "回执状态已投影；原文不展示",
          "verification": {
            "registeredStatus": "verified",
            "currentStatus": "verified",
            "comparisonStatus": "match"
          },
          "branchBinding": {
            "agentId": "kimi",
            "hostRef": "HOST-3",
            "sessionRef": "SESSION-3",
            "attemptId": "REF-9",
            "assignmentId": "REF-10"
          },
          "messageBinding": {
            "messageId": "REF-6",
            "senderAgentId": "dsh",
            "senderHostRef": "HOST-2",
            "senderSessionRef": "SESSION-2",
            "senderAttemptId": "REF-7",
            "senderAssignmentId": "REF-8",
            "recipientAgentId": "kimi",
            "recipientHostRef": "HOST-3",
            "recipientSessionRef": "SESSION-3",
            "recipientAttemptId": "REF-9",
            "assignmentId": "REF-10",
            "dispatchReceiptId": "REF-11",
            "messageDeliveryReceiptId": "REF-12"
          },
          "artifacts": [
            {
              "id": "REF-20",
              "name": "工件（名称不展示）",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            },
            {
              "id": "REF-21",
              "name": "工件（名称不展示）",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            }
          ]
        },
        {
          "id": "REF-22",
          "attemptId": "REF-23",
          "kind": "returned",
          "time": "2026-11-18T14:26:52+08:00",
          "summary": "回执状态已投影；原文不展示",
          "verification": {
            "registeredStatus": "verified",
            "currentStatus": "verified",
            "comparisonStatus": "match"
          },
          "branchBinding": {
            "agentId": "kimi",
            "hostRef": "HOST-3",
            "sessionRef": "SESSION-3",
            "attemptId": "REF-23",
            "assignmentId": "REF-10"
          },
          "messageBinding": {},
          "artifacts": [
            {
              "id": "REF-24",
              "name": "工件（名称不展示）",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            }
          ]
        }
      ],
      "acceptances": [
        {
          "id": "REF-5",
          "attemptId": "REF-9",
          "receiptId": "REF-4",
          "acceptedAt": "2026-11-18T14:32:10+08:00",
          "verificationState": "verified",
          "branchBinding": {
            "agentId": "kimi",
            "hostRef": "HOST-3",
            "sessionRef": "SESSION-3",
            "attemptId": "REF-9",
            "assignmentId": "REF-10"
          },
          "artifactIds": [
            "REF-20",
            "REF-21"
          ]
        }
      ],
      "subagents": []
    }
  ],
  "userActions": [
    {
      "id": "REF-25",
      "agentId": "codex",
      "type": "merge-approval",
      "branch": {
        "agentId": "kimi",
        "receiptId": "REF-4"
      },
      "evidence": [],
      "title": "原应用待处理",
      "instruction": "到原应用核对；看板不执行写操作"
    }
  ],
  "messages": [
    {
      "id": "REF-6",
      "from": "dsh",
      "to": "kimi",
      "sentAt": "2026-11-18T14:28:44+08:00",
      "acknowledgedAt": "2026-11-18T14:29:02+08:00",
      "state": "delivered",
      "receiverReceiptId": "REF-14",
      "codexSummaryReceiptId": "REF-3",
      "title": "消息（正文不展示）",
      "question": "消息正文不在看板展示。",
      "contextSummary": "",
      "binding": {
        "messageId": "REF-6",
        "senderAgentId": "dsh",
        "senderHostRef": "HOST-2",
        "senderSessionRef": "SESSION-2",
        "senderAttemptId": "REF-7",
        "senderAssignmentId": "REF-8",
        "recipientAgentId": "kimi",
        "recipientHostRef": "HOST-3",
        "recipientSessionRef": "SESSION-3",
        "recipientAttemptId": "REF-9",
        "assignmentId": "REF-10",
        "dispatchReceiptId": "REF-11",
        "messageDeliveryReceiptId": "REF-12"
      },
      "dispatchReceipt": {
        "messageId": "REF-6",
        "senderAgentId": "dsh",
        "senderHostRef": "HOST-2",
        "senderSessionRef": "SESSION-2",
        "senderAttemptId": "REF-7",
        "senderAssignmentId": "REF-8",
        "recipientAgentId": "kimi",
        "recipientHostRef": "HOST-3",
        "recipientSessionRef": "SESSION-3",
        "recipientAttemptId": "REF-9",
        "assignmentId": "REF-10",
        "id": "REF-11",
        "time": "2026-11-18T14:28:44+08:00"
      },
      "deliveryReceipt": {
        "messageId": "REF-6",
        "senderAgentId": "dsh",
        "senderHostRef": "HOST-2",
        "senderSessionRef": "SESSION-2",
        "senderAttemptId": "REF-7",
        "senderAssignmentId": "REF-8",
        "recipientAgentId": "kimi",
        "recipientHostRef": "HOST-3",
        "recipientSessionRef": "SESSION-3",
        "recipientAttemptId": "REF-9",
        "assignmentId": "REF-10",
        "dispatchReceiptId": "REF-11",
        "id": "REF-12",
        "time": "2026-11-18T14:29:02+08:00"
      },
      "receiverReceiptLink": {
        "receiptId": "REF-14",
        "messageId": "REF-6",
        "responseReceiptId": "REF-4",
        "sourceRef": "SOURCE-2",
        "sourceVerified": true,
        "messageBinding": {
          "messageId": "REF-6",
          "senderAgentId": "dsh",
          "senderHostRef": "HOST-2",
          "senderSessionRef": "SESSION-2",
          "senderAttemptId": "REF-7",
          "senderAssignmentId": "REF-8",
          "recipientAgentId": "kimi",
          "recipientHostRef": "HOST-3",
          "recipientSessionRef": "SESSION-3",
          "recipientAttemptId": "REF-9",
          "assignmentId": "REF-10",
          "dispatchReceiptId": "REF-11",
          "messageDeliveryReceiptId": "REF-12"
        }
      },
      "codexSummaryReceiptLink": {
        "receiptId": "REF-3",
        "messageId": "REF-6",
        "responseReceiptId": "REF-4",
        "acceptanceId": "REF-5",
        "sourceRef": "SOURCE-1",
        "sourceVerified": true,
        "messageBinding": {
          "messageId": "REF-6",
          "senderAgentId": "dsh",
          "senderHostRef": "HOST-2",
          "senderSessionRef": "SESSION-2",
          "senderAttemptId": "REF-7",
          "senderAssignmentId": "REF-8",
          "recipientAgentId": "kimi",
          "recipientHostRef": "HOST-3",
          "recipientSessionRef": "SESSION-3",
          "recipientAttemptId": "REF-9",
          "assignmentId": "REF-10",
          "dispatchReceiptId": "REF-11",
          "messageDeliveryReceiptId": "REF-12"
        }
      },
      "response": {
        "deliveryReceiptId": "REF-4",
        "answer": "回复正文不在看板展示。",
        "evidence": []
      }
    },
    {
      "id": "REF-26",
      "from": "codex",
      "to": "all",
      "sentAt": "2026-11-18T14:24:00+08:00",
      "acknowledgedAt": "2026-11-18T14:24:12+08:00",
      "title": "消息（正文不展示）",
      "question": "消息正文不在看板展示。",
      "contextSummary": "",
      "binding": {},
      "dispatchReceipt": {},
      "deliveryReceipt": {},
      "receiverReceiptLink": {
        "messageBinding": {}
      },
      "codexSummaryReceiptLink": {
        "messageBinding": {}
      },
      "response": null
    }
  ],
  "exceptions": [
    {
      "id": "REF-27",
      "agentId": "dsh",
      "type": "ack-timeout",
      "lastReceiptAt": "2026-11-18T14:23:58+08:00",
      "lastConfirmedAt": "2026-11-18T14:24:02+08:00",
      "timeoutAfterSeconds": 300,
      "stop": {
        "state": "unknown",
        "scope": {},
        "host": {},
        "pendingWritesEvidence": {}
      },
      "summary": "异常详情在原应用核对。",
      "nextAction": "回原应用核对；看板不执行写操作"
    },
    {
      "id": "REF-28",
      "agentId": "dsh",
      "type": "ack-timeout",
      "lastReceiptAt": "2026-11-18T14:20:10+08:00",
      "lastConfirmedAt": "2026-11-18T14:20:12+08:00",
      "timeoutAfterSeconds": 300,
      "stop": {
        "state": "confirmed",
        "stoppedAt": "2026-11-18T14:26:01+08:00",
        "scope": {
          "hostRef": "HOST-2",
          "sessionRef": "SESSION-2",
          "taskId": "REF-29",
          "attemptId": "REF-7"
        },
        "host": {
          "eventId": "REF-30",
          "stoppedAt": "2026-11-18T14:26:00+08:00",
          "hostRef": "HOST-2",
          "sessionRef": "SESSION-2",
          "taskId": "REF-29",
          "attemptId": "REF-7"
        },
        "expectedSubtaskIds": [
          "REF-31"
        ],
        "subtasks": [
          {
            "id": "REF-31",
            "eventId": "REF-32",
            "stoppedAt": "2026-11-18T14:26:01+08:00",
            "hostRef": "HOST-2",
            "sessionRef": "SESSION-2",
            "taskId": "REF-29",
            "attemptId": "REF-7"
          }
        ],
        "pendingWritesEvidence": {
          "eventId": "REF-33",
          "checkedAt": "2026-11-18T14:26:02+08:00",
          "pendingWrites": 0,
          "hostRef": "HOST-2",
          "sessionRef": "SESSION-2",
          "taskId": "REF-29",
          "attemptId": "REF-7"
        }
      },
      "summary": "异常详情在原应用核对。",
      "nextAction": "回原应用核对；看板不执行写操作"
    }
  ],
  "contractCases": [
    {
      "id": "REF-34",
      "title": "契约边界样例",
      "description": "边界说明不在公开投影展示。",
      "agent": {
        "sessionRef": "SESSION-4",
        "hostRef": "HOST-4",
        "id": "AGENT-1",
        "sessionTitle": "原会话（标题不展示）",
        "name": "参与端",
        "shortName": "参",
        "harness": "其他",
        "role": "任务职责由投影提供",
        "activity": {
          "state": "waiting-context"
        },
        "assignment": {
          "id": "REF-35",
          "currentAttemptId": "REF-36",
          "title": "原会话分支",
          "stage": {},
          "summary": "只读状态投影；原文不展示。",
          "next": "回原应用核对"
        },
        "receipts": [
          {
            "id": "REF-37",
            "attemptId": "REF-38",
            "kind": "returned",
            "time": "2026-11-18T14:00:00+08:00",
            "summary": "回执状态已投影；原文不展示",
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "verified",
              "comparisonStatus": "match"
            },
            "branchBinding": {
              "agentId": "AGENT-1",
              "hostRef": "HOST-4",
              "sessionRef": "SESSION-4",
              "attemptId": "REF-38",
              "assignmentId": "REF-35"
            },
            "messageBinding": {},
            "artifacts": [
              {
                "id": "REF-39",
                "name": "工件（名称不展示）",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ]
          },
          {
            "id": "REF-40",
            "attemptId": "REF-36",
            "kind": "returned",
            "time": "2026-11-18T14:10:00+08:00",
            "summary": "回执状态已投影；原文不展示",
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "verified",
              "comparisonStatus": "match"
            },
            "branchBinding": {
              "agentId": "AGENT-1",
              "hostRef": "HOST-4",
              "sessionRef": "SESSION-4",
              "attemptId": "REF-36",
              "assignmentId": "REF-35"
            },
            "messageBinding": {},
            "artifacts": [
              {
                "id": "REF-39",
                "name": "工件（名称不展示）",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ]
          }
        ],
        "acceptances": [
          {
            "id": "REF-41",
            "attemptId": "REF-38",
            "receiptId": "REF-37",
            "acceptedAt": "2026-11-18T14:01:00+08:00",
            "verificationState": "verified",
            "branchBinding": {
              "agentId": "AGENT-1",
              "hostRef": "HOST-4",
              "sessionRef": "SESSION-4",
              "attemptId": "REF-38",
              "assignmentId": "REF-35"
            },
            "artifactIds": [
              "REF-39"
            ]
          }
        ],
        "subagents": []
      }
    },
    {
      "id": "REF-42",
      "title": "契约边界样例",
      "description": "边界说明不在公开投影展示。",
      "agent": {
        "sessionRef": "SESSION-5",
        "hostRef": "HOST-5",
        "id": "AGENT-2",
        "sessionTitle": "原会话（标题不展示）",
        "name": "参与端",
        "shortName": "参",
        "harness": "其他",
        "role": "任务职责由投影提供",
        "activity": {
          "state": "waiting-context"
        },
        "assignment": {
          "id": "REF-43",
          "currentAttemptId": "REF-44",
          "title": "原会话分支",
          "stage": {},
          "summary": "只读状态投影；原文不展示。",
          "next": "回原应用核对"
        },
        "receipts": [
          {
            "id": "REF-45",
            "attemptId": "REF-44",
            "kind": "returned",
            "time": "2026-11-18T14:12:00+08:00",
            "summary": "回执状态已投影；原文不展示",
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "missing",
              "comparisonStatus": "unknown"
            },
            "branchBinding": {
              "agentId": "AGENT-2",
              "hostRef": "HOST-5",
              "sessionRef": "SESSION-5",
              "attemptId": "REF-44",
              "assignmentId": "REF-43"
            },
            "messageBinding": {},
            "artifacts": [
              {
                "id": "REF-46",
                "name": "工件（名称不展示）",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ]
          }
        ],
        "acceptances": [],
        "subagents": []
      }
    },
    {
      "id": "REF-47",
      "title": "契约边界样例",
      "description": "边界说明不在公开投影展示。",
      "agent": {
        "sessionRef": "SESSION-6",
        "hostRef": "HOST-6",
        "id": "AGENT-3",
        "sessionTitle": "原会话（标题不展示）",
        "name": "参与端",
        "shortName": "参",
        "harness": "其他",
        "role": "任务职责由投影提供",
        "activity": {
          "state": "waiting-context"
        },
        "assignment": {
          "id": "REF-48",
          "currentAttemptId": "REF-49",
          "title": "原会话分支",
          "stage": {},
          "summary": "只读状态投影；原文不展示。",
          "next": "回原应用核对"
        },
        "receipts": [
          {
            "id": "REF-50",
            "attemptId": "REF-49",
            "kind": "returned",
            "time": "2026-11-18T14:14:00+08:00",
            "summary": "回执状态已投影；原文不展示",
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "verified",
              "comparisonStatus": "mismatch"
            },
            "branchBinding": {
              "agentId": "AGENT-3",
              "hostRef": "HOST-6",
              "sessionRef": "SESSION-6",
              "attemptId": "REF-49",
              "assignmentId": "REF-48"
            },
            "messageBinding": {},
            "artifacts": [
              {
                "id": "REF-46",
                "name": "工件（名称不展示）",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ]
          }
        ],
        "acceptances": [
          {
            "id": "REF-51",
            "attemptId": "REF-49",
            "receiptId": "REF-50",
            "acceptedAt": "2026-11-18T14:15:00+08:00",
            "verificationState": "verified",
            "branchBinding": {
              "agentId": "AGENT-3",
              "hostRef": "HOST-6",
              "sessionRef": "SESSION-6",
              "attemptId": "REF-49",
              "assignmentId": "REF-48"
            },
            "artifactIds": [
              "REF-46"
            ]
          }
        ],
        "subagents": []
      }
    }
  ],
  "projectionIssues": [],
  "publicProjection": true,
  "extensionScenario": {
    "id": "REF-52",
    "title": "四卡布局样例",
    "description": "独立合成场景，用于验证更多参与者；真实试点仍只有三端。",
    "participantRefs": [
      "codex",
      "dsh",
      "kimi"
    ],
    "agents": [
      {
        "hostRef": "HOST-7",
        "syntheticExtension": true,
        "id": "AGENT-4",
        "sessionTitle": "原会话（标题不展示）",
        "name": "参与端",
        "shortName": "参",
        "harness": "synthetic-extension",
        "role": "任务职责由投影提供",
        "activity": {
          "state": "executing"
        },
        "assignment": {
          "id": "REF-53",
          "currentAttemptId": "REF-54",
          "title": "原会话分支",
          "stage": {},
          "summary": "只读状态投影；原文不展示。",
          "next": "回原应用核对"
        },
        "receipts": [
          {
            "id": "REF-55",
            "attemptId": "REF-54",
            "kind": "returned",
            "time": "2026-11-18T14:30:30+08:00",
            "summary": "回执状态已投影；原文不展示",
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "verified",
              "comparisonStatus": "match"
            },
            "branchBinding": {
              "agentId": "AGENT-4",
              "hostRef": "HOST-7",
              "attemptId": "REF-54",
              "assignmentId": "REF-53"
            },
            "messageBinding": {},
            "artifacts": [
              {
                "id": "REF-56",
                "name": "工件（名称不展示）",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ]
          }
        ],
        "acceptances": [],
        "subagents": []
      }
    ]
  }
};
