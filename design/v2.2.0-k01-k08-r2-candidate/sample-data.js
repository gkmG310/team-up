window.SANYUAN_SAMPLE = {
  "contractVersion": "2.2.0",
  "contractStatus": "candidate-awaiting-dsh-confirmation",
  "synthetic": true,
  "scenarioId": "three-way-evidence-contract-v2.2-candidate",
  "snapshotAt": "2026-11-18T14:32:18+08:00",
  "source": {
    "kind": "synthetic",
    "snapshotId": "SN-DEMO-024-V2-2",
    "origin": "offline-fixture",
    "connectedToNativeSessions": false
  },
  "pilot": {
    "productionOwner": "Codex 产品官",
    "scopeAuthority": "codex",
    "nativeContextGoal": true,
    "sessions": {
      "codex": "调研官 | 新能力",
      "dsh": "调研 | SampleApp",
      "kimi": "你是谁"
    }
  },
  "backendMissingForProduction": [
    "可信适配器来源身份、采集时间、快照 ID 及宿主单调序号",
    "参与者全局唯一 ID、当前尝试和宿主冻结记录",
    "对实际工件字节计算的 SHA-256、算法及规范化规则",
    "逐消息冻结的接收会话、尝试、派工与送达回执及交回因果绑定",
    "验收记录来源、同 ID 同内容的可验证幂等证据",
    "完整子任务清单、宿主及子任务停写事件、独立停写回读",
    "userActions[].branch 的实时回执与工件绑定"
  ],
  "task": {
    "id": "DEMO-024",
    "round": 1,
    "title": "汇总三端窗口约束与回执规则",
    "goal": "形成轻量 Windows 进度窗规格与合并清单",
    "originator": "codex",
    "stage": {
      "current": 3,
      "total": 4,
      "label": "汇总问答证据链"
    },
    "updatedAt": "2026-11-18T14:32:18+08:00"
  },
  "agents": [
    {
      "id": "codex",
      "name": "Codex",
      "shortName": "C",
      "sessionTitle": "调研官 | 新能力",
      "role": "派工与合并",
      "activity": {
        "state": "executing"
      },
      "assignment": {
        "id": "A-C-03",
        "currentAttemptId": "AT-C-03",
        "title": "汇总 DSH → Kimi 问答证据链",
        "stage": {
          "current": 3,
          "total": 4,
          "label": "一致性检查"
        },
        "summary": "已接收 Q-014 闭环证据，正在核对合并范围与验收记录。",
        "next": "完成合并清单；DSH 补充回执仍待验收"
      },
      "receipts": [
        {
          "id": "R-C-09",
          "attemptId": "AT-C-03",
          "kind": "progress",
          "time": "2026-11-18T14:32:18+08:00",
          "summary": "登记 Q-014 问答证据链，DSH 补充回执待验收",
          "sourceRef": "SIM-CODEX-REVIEW",
          "sourceVerified": true,
          "messageBinding": {
            "messageId": "Q-014",
            "recipientAgentId": "kimi",
            "recipientSessionRef": "SIM-SESSION-KIMI",
            "recipientAttemptId": "AT-K-04",
            "assignmentId": "A-K-04",
            "dispatchReceiptId": "SIM-DISPATCH-Q014",
            "messageDeliveryReceiptId": "SIM-DELIVERY-Q014",
            "senderAgentId": "dsh",
            "senderHostRef": "SIM-DSH-HOST",
            "senderSessionRef": "SIM-SESSION-DSH",
            "senderAttemptId": "AT-D-04",
            "senderAssignmentId": "A-D-04",
            "recipientHostRef": "SIM-HOST-KIMI"
          },
          "branchBinding": {
            "agentId": "codex",
            "hostRef": "SIM-HOST-CODEX",
            "sessionRef": "SIM-SESSION-CODEX",
            "attemptId": "AT-C-03",
            "assignmentId": "A-C-03"
          },
          "responseReceiptId": "R-K-09",
          "acceptanceId": "CA-K-09"
        },
        {
          "id": "R-C-08",
          "attemptId": "AT-C-03",
          "kind": "progress",
          "time": "2026-11-18T14:32:10+08:00",
          "summary": "验收 Kimi 的 Q-014 回复与证据，记录 CA-K-09",
          "branchBinding": {
            "agentId": "codex",
            "hostRef": "SIM-HOST-CODEX",
            "sessionRef": "SIM-SESSION-CODEX",
            "attemptId": "AT-C-03",
            "assignmentId": "A-C-03"
          }
        }
      ],
      "acceptances": [],
      "subagents": [
        {
          "name": "约束核对",
          "state": "executing"
        }
      ],
      "harness": "codex",
      "sessionRef": "SIM-SESSION-CODEX",
      "hostRef": "SIM-HOST-CODEX"
    },
    {
      "id": "dsh",
      "name": "DSH",
      "shortName": "D",
      "sessionTitle": "调研 | SampleApp",
      "role": "窗口约束",
      "activity": {
        "state": "waiting-context"
      },
      "assignment": {
        "id": "A-D-04",
        "currentAttemptId": "AT-D-04",
        "title": "交回窗口与焦点约束",
        "stage": {
          "current": 4,
          "total": 4,
          "label": "补充已交回"
        },
        "summary": "已收到 Kimi 的证据 E-K-14，并将焦点约束并入最新交回。",
        "next": "等待 Codex 验收，不自行新增任务或扩大范围"
      },
      "receipts": [
        {
          "id": "R-D-09",
          "attemptId": "AT-D-04",
          "kind": "returned",
          "time": "2026-11-18T14:32:06+08:00",
          "summary": "收到 E-K-14，交回窗口约束与焦点补充",
          "receiptHash": {
            "registeredSha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a",
            "actualSha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a"
          },
          "artifacts": [
            {
              "id": "layout",
              "name": "windows-layout.md",
              "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            },
            {
              "id": "dpi",
              "name": "dpi-matrix.md",
              "sha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            },
            {
              "id": "focus",
              "name": "focus-constraints.md",
              "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            }
          ],
          "sourceRef": "SIM-DSH-ADAPTER",
          "sourceVerified": true,
          "verification": {
            "registeredStatus": "verified",
            "currentStatus": "verified",
            "comparisonStatus": "match"
          },
          "messageBinding": {
            "messageId": "Q-014",
            "recipientAgentId": "kimi",
            "recipientSessionRef": "SIM-SESSION-KIMI",
            "recipientAttemptId": "AT-K-04",
            "assignmentId": "A-K-04",
            "dispatchReceiptId": "SIM-DISPATCH-Q014",
            "messageDeliveryReceiptId": "SIM-DELIVERY-Q014",
            "senderAgentId": "dsh",
            "senderHostRef": "SIM-DSH-HOST",
            "senderSessionRef": "SIM-SESSION-DSH",
            "senderAttemptId": "AT-D-04",
            "senderAssignmentId": "A-D-04",
            "recipientHostRef": "SIM-HOST-KIMI"
          },
          "branchBinding": {
            "agentId": "dsh",
            "hostRef": "SIM-DSH-HOST",
            "sessionRef": "SIM-SESSION-DSH",
            "attemptId": "AT-D-04",
            "assignmentId": "A-D-04"
          },
          "responseReceiptId": "R-K-09"
        },
        {
          "id": "R-D-08",
          "attemptId": "AT-D-04",
          "kind": "progress",
          "time": "2026-11-18T14:30:06+08:00",
          "summary": "暂停布局补充，等待 Q-014 的上下文回复",
          "branchBinding": {
            "agentId": "dsh",
            "hostRef": "SIM-DSH-HOST",
            "sessionRef": "SIM-SESSION-DSH",
            "attemptId": "AT-D-04",
            "assignmentId": "A-D-04"
          }
        },
        {
          "id": "R-D-07",
          "attemptId": "AT-D-04",
          "kind": "returned",
          "time": "2026-11-18T14:27:41+08:00",
          "summary": "交回窗口尺寸、间距与 DPI 建议",
          "receiptHash": {
            "registeredSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
            "actualSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710"
          },
          "artifacts": [
            {
              "id": "layout",
              "name": "windows-layout.md",
              "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            },
            {
              "id": "dpi",
              "name": "dpi-matrix.md",
              "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            }
          ],
          "verification": {
            "registeredStatus": "verified",
            "currentStatus": "verified",
            "comparisonStatus": "match"
          },
          "branchBinding": {
            "agentId": "dsh",
            "hostRef": "SIM-DSH-HOST",
            "sessionRef": "SIM-SESSION-DSH",
            "attemptId": "AT-D-04",
            "assignmentId": "A-D-04"
          }
        }
      ],
      "acceptances": [],
      "subagents": [
        {
          "name": "DPI 核对",
          "state": "returned"
        }
      ],
      "harness": "dsh",
      "sessionRef": "SIM-SESSION-DSH",
      "hostRef": "SIM-DSH-HOST"
    },
    {
      "id": "kimi",
      "name": "Kimi Code",
      "shortName": "K",
      "sessionTitle": "你是谁",
      "role": "交互与证据",
      "activity": {
        "state": "waiting-context"
      },
      "assignment": {
        "id": "A-K-04",
        "currentAttemptId": "AT-K-04",
        "title": "回复 DSH 并提交焦点证据",
        "stage": {
          "current": 3,
          "total": 3,
          "label": "证据链已登记"
        },
        "summary": "Q-014 回复与证据已交回，验收状态由下方证据区判定。",
        "next": "保持原会话，等待 Codex 最终合并"
      },
      "receipts": [
        {
          "id": "R-K-09",
          "attemptId": "AT-K-04",
          "kind": "returned",
          "time": "2026-11-18T14:31:52+08:00",
          "summary": "回复 Q-014，附 Tab 顺序与 200% 缩放合成证据",
          "receiptHash": {
            "registeredSha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a",
            "actualSha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a"
          },
          "artifacts": [
            {
              "id": "focus-order",
              "name": "focus-order.md",
              "sha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            },
            {
              "id": "keyboard-evidence",
              "name": "keyboard-evidence.json",
              "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            }
          ],
          "messageBinding": {
            "messageId": "Q-014",
            "recipientAgentId": "kimi",
            "recipientSessionRef": "SIM-SESSION-KIMI",
            "recipientAttemptId": "AT-K-04",
            "assignmentId": "A-K-04",
            "dispatchReceiptId": "SIM-DISPATCH-Q014",
            "messageDeliveryReceiptId": "SIM-DELIVERY-Q014",
            "senderAgentId": "dsh",
            "senderHostRef": "SIM-DSH-HOST",
            "senderSessionRef": "SIM-SESSION-DSH",
            "senderAttemptId": "AT-D-04",
            "senderAssignmentId": "A-D-04",
            "recipientHostRef": "SIM-HOST-KIMI"
          },
          "verification": {
            "registeredStatus": "verified",
            "currentStatus": "verified",
            "comparisonStatus": "match"
          },
          "branchBinding": {
            "agentId": "kimi",
            "hostRef": "SIM-HOST-KIMI",
            "sessionRef": "SIM-SESSION-KIMI",
            "attemptId": "AT-K-04",
            "assignmentId": "A-K-04"
          }
        },
        {
          "id": "R-K-06",
          "attemptId": "AT-K-03",
          "kind": "returned",
          "time": "2026-11-18T14:26:52+08:00",
          "summary": "旧尝试的状态规则交回，不作为当前尝试验收依据",
          "receiptHash": {
            "registeredSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
            "actualSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710"
          },
          "artifacts": [
            {
              "id": "status-evidence",
              "name": "status-evidence.md",
              "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "verification": {
                "registeredStatus": "verified",
                "currentStatus": "verified",
                "comparisonStatus": "match"
              }
            }
          ],
          "verification": {
            "registeredStatus": "verified",
            "currentStatus": "verified",
            "comparisonStatus": "match"
          },
          "branchBinding": {
            "agentId": "kimi",
            "hostRef": "SIM-HOST-KIMI",
            "sessionRef": "SIM-SESSION-KIMI",
            "attemptId": "AT-K-03",
            "assignmentId": "A-K-04"
          }
        }
      ],
      "acceptances": [
        {
          "id": "CA-K-09",
          "attemptId": "AT-K-04",
          "receiptId": "R-K-09",
          "acceptedAt": "2026-11-18T14:32:10+08:00",
          "artifactHashes": {
            "focus-order": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a",
            "keyboard-evidence": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710"
          },
          "verificationState": "verified",
          "artifactIds": [
            "focus-order",
            "keyboard-evidence"
          ],
          "branchBinding": {
            "agentId": "kimi",
            "hostRef": "SIM-HOST-KIMI",
            "sessionRef": "SIM-SESSION-KIMI",
            "attemptId": "AT-K-04",
            "assignmentId": "A-K-04"
          }
        }
      ],
      "subagents": [
        {
          "name": "可访问性核对",
          "state": "returned"
        }
      ],
      "harness": "kimi-code",
      "sessionRef": "SIM-SESSION-KIMI",
      "hostRef": "SIM-HOST-KIMI"
    }
  ],
  "userActions": [
    {
      "id": "U-01",
      "agentId": "codex",
      "type": "merge-approval",
      "branch": {
        "agentId": "kimi",
        "receiptId": "R-K-09"
      },
      "title": "Kimi 工件合并",
      "instruction": "到 Codex「调研官 | 新能力」原会话确认合并范围",
      "evidence": [
        "仅合并当前尝试 AT-K-04",
        "工件哈希须与 CA-K-09 一致",
        "DSH 最新交回不在本次合并内"
      ]
    }
  ],
  "messages": [
    {
      "id": "Q-014",
      "from": "dsh",
      "to": "kimi",
      "sentAt": "2026-11-18T14:28:44+08:00",
      "acknowledgedAt": "2026-11-18T14:29:02+08:00",
      "title": "420px 窗口如何安排键盘焦点？",
      "question": "紧凑窗口改为单列后，当前任务、待办和三方详情的焦点顺序是否保持 DOM 顺序？展开回执时焦点应落在哪里？",
      "contextSummary": "DSH 已交回布局约束；当前只需键盘与缩放规则，不需要重复窗口尺寸建议。",
      "permissionNote": "合成消息设定：问题进入 Kimi Code「你是谁」后，沿用其历史、记忆、规则、工作区和原生权限；看板不转交审批权。",
      "response": {
        "deliveryReceiptId": "R-K-09",
        "answer": "保持 DOM 顺序。展开后焦点留在原 summary，不自动跳入详情；收起时焦点同样不移动。420px 与 200% 缩放均为单列，无横向滚动。",
        "evidence": [
          {
            "id": "E-K-14",
            "summary": "合成键盘走查：当前任务 → 用户待办 → Codex / DSH / Kimi → 跨端消息；每项详情以 Enter / Space 展开。"
          }
        ]
      },
      "receiverReceiptId": "R-D-09",
      "codexSummaryReceiptId": "R-C-09",
      "binding": {
        "messageId": "Q-014",
        "recipientAgentId": "kimi",
        "recipientSessionRef": "SIM-SESSION-KIMI",
        "recipientAttemptId": "AT-K-04",
        "assignmentId": "A-K-04",
        "dispatchReceiptId": "SIM-DISPATCH-Q014",
        "messageDeliveryReceiptId": "SIM-DELIVERY-Q014",
        "senderAgentId": "dsh",
        "senderHostRef": "SIM-DSH-HOST",
        "senderSessionRef": "SIM-SESSION-DSH",
        "senderAttemptId": "AT-D-04",
        "senderAssignmentId": "A-D-04",
        "recipientHostRef": "SIM-HOST-KIMI"
      },
      "dispatchReceipt": {
        "id": "SIM-DISPATCH-Q014",
        "messageId": "Q-014",
        "recipientAgentId": "kimi",
        "recipientSessionRef": "SIM-SESSION-KIMI",
        "recipientAttemptId": "AT-K-04",
        "assignmentId": "A-K-04",
        "time": "2026-11-18T14:28:44+08:00",
        "senderAgentId": "dsh",
        "senderHostRef": "SIM-DSH-HOST",
        "senderSessionRef": "SIM-SESSION-DSH",
        "senderAttemptId": "AT-D-04",
        "senderAssignmentId": "A-D-04",
        "recipientHostRef": "SIM-HOST-KIMI"
      },
      "deliveryReceipt": {
        "id": "SIM-DELIVERY-Q014",
        "dispatchReceiptId": "SIM-DISPATCH-Q014",
        "messageId": "Q-014",
        "recipientAgentId": "kimi",
        "recipientSessionRef": "SIM-SESSION-KIMI",
        "recipientAttemptId": "AT-K-04",
        "assignmentId": "A-K-04",
        "time": "2026-11-18T14:29:02+08:00",
        "senderAgentId": "dsh",
        "senderHostRef": "SIM-DSH-HOST",
        "senderSessionRef": "SIM-SESSION-DSH",
        "senderAttemptId": "AT-D-04",
        "senderAssignmentId": "A-D-04",
        "recipientHostRef": "SIM-HOST-KIMI"
      },
      "receiverReceiptLink": {
        "receiptId": "R-D-09",
        "messageId": "Q-014",
        "responseReceiptId": "R-K-09",
        "sourceRef": "SIM-DSH-ADAPTER",
        "sourceVerified": true,
        "messageBinding": {
          "messageId": "Q-014",
          "recipientAgentId": "kimi",
          "recipientSessionRef": "SIM-SESSION-KIMI",
          "recipientAttemptId": "AT-K-04",
          "assignmentId": "A-K-04",
          "dispatchReceiptId": "SIM-DISPATCH-Q014",
          "messageDeliveryReceiptId": "SIM-DELIVERY-Q014",
          "senderAgentId": "dsh",
          "senderHostRef": "SIM-DSH-HOST",
          "senderSessionRef": "SIM-SESSION-DSH",
          "senderAttemptId": "AT-D-04",
          "senderAssignmentId": "A-D-04",
          "recipientHostRef": "SIM-HOST-KIMI"
        }
      },
      "codexSummaryReceiptLink": {
        "receiptId": "R-C-09",
        "messageId": "Q-014",
        "responseReceiptId": "R-K-09",
        "acceptanceId": "CA-K-09",
        "sourceRef": "SIM-CODEX-REVIEW",
        "sourceVerified": true,
        "messageBinding": {
          "messageId": "Q-014",
          "recipientAgentId": "kimi",
          "recipientSessionRef": "SIM-SESSION-KIMI",
          "recipientAttemptId": "AT-K-04",
          "assignmentId": "A-K-04",
          "dispatchReceiptId": "SIM-DISPATCH-Q014",
          "messageDeliveryReceiptId": "SIM-DELIVERY-Q014",
          "senderAgentId": "dsh",
          "senderHostRef": "SIM-DSH-HOST",
          "senderSessionRef": "SIM-SESSION-DSH",
          "senderAttemptId": "AT-D-04",
          "senderAssignmentId": "A-D-04",
          "recipientHostRef": "SIM-HOST-KIMI"
        }
      },
      "state": "delivered"
    },
    {
      "id": "Q-011",
      "from": "codex",
      "to": "all",
      "sentAt": "2026-11-18T14:24:00+08:00",
      "acknowledgedAt": "2026-11-18T14:24:12+08:00",
      "title": "第 1 轮并行派工",
      "question": "Codex 核对合并边界；DSH 提供窗口约束；Kimi Code 提供状态与焦点规则。",
      "contextSummary": "三端在各自原桌面会话执行，可调用原生子 Agent；仅 Codex 新增任务、调整范围与最终合并；进度窗只读。",
      "permissionNote": "设计目标：各端继续使用自己的历史、记忆、全局与项目规则、工作区和原生权限审批。"
    }
  ],
  "contractCases": [
    {
      "id": "CASE-NEW-01",
      "title": "新交回使原验收失效",
      "description": "旧尝试已有验收；当前尝试出现新交回后，原验收不能沿用。",
      "agent": {
        "id": "case-new",
        "name": "Kimi Code",
        "assignment": {
          "currentAttemptId": "AT-CASE-02",
          "id": "SIM-CASE-ASSIGNMENT-case-new"
        },
        "receipts": [
          {
            "id": "R-CASE-01",
            "attemptId": "AT-CASE-01",
            "kind": "returned",
            "time": "2026-11-18T14:00:00+08:00",
            "summary": "旧尝试交回",
            "receiptHash": {
              "registeredSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "actualSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710"
            },
            "artifacts": [
              {
                "id": "rules",
                "name": "rules.md",
                "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ],
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "verified",
              "comparisonStatus": "match"
            },
            "branchBinding": {
              "agentId": "case-new",
              "hostRef": "SIM-CASE-HOST-case-new",
              "sessionRef": "SIM-CASE-SESSION-case-new",
              "attemptId": "AT-CASE-01",
              "assignmentId": "SIM-CASE-ASSIGNMENT-case-new"
            }
          },
          {
            "id": "R-CASE-02",
            "attemptId": "AT-CASE-02",
            "kind": "returned",
            "time": "2026-11-18T14:10:00+08:00",
            "summary": "当前尝试的新交回",
            "receiptHash": {
              "registeredSha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a",
              "actualSha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a"
            },
            "artifacts": [
              {
                "id": "rules",
                "name": "rules.md",
                "sha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ],
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "verified",
              "comparisonStatus": "match"
            },
            "branchBinding": {
              "agentId": "case-new",
              "hostRef": "SIM-CASE-HOST-case-new",
              "sessionRef": "SIM-CASE-SESSION-case-new",
              "attemptId": "AT-CASE-02",
              "assignmentId": "SIM-CASE-ASSIGNMENT-case-new"
            }
          }
        ],
        "acceptances": [
          {
            "id": "CA-CASE-01",
            "attemptId": "AT-CASE-01",
            "receiptId": "R-CASE-01",
            "acceptedAt": "2026-11-18T14:01:00+08:00",
            "artifactHashes": {
              "rules": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710"
            },
            "verificationState": "verified",
            "artifactIds": [
              "rules"
            ],
            "branchBinding": {
              "agentId": "case-new",
              "hostRef": "SIM-CASE-HOST-case-new",
              "sessionRef": "SIM-CASE-SESSION-case-new",
              "attemptId": "AT-CASE-01",
              "assignmentId": "SIM-CASE-ASSIGNMENT-case-new"
            }
          }
        ],
        "activity": {
          "state": "waiting-context"
        },
        "hostRef": "SIM-CASE-HOST-case-new",
        "sessionRef": "SIM-CASE-SESSION-case-new"
      }
    },
    {
      "id": "CASE-HASH-02",
      "title": "哈希缺失，待核",
      "description": "实算哈希缺失时只能显示待核，不能声称哈希不匹配。",
      "agent": {
        "id": "case-missing",
        "name": "Kimi Code",
        "assignment": {
          "currentAttemptId": "AT-CASE-03",
          "id": "SIM-CASE-ASSIGNMENT-case-missing"
        },
        "receipts": [
          {
            "id": "R-CASE-03",
            "attemptId": "AT-CASE-03",
            "kind": "returned",
            "time": "2026-11-18T14:12:00+08:00",
            "summary": "已交回，但实算回执哈希缺失",
            "receiptHash": {
              "registeredSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "actualSha256": null
            },
            "artifacts": [
              {
                "id": "evidence",
                "name": "evidence.md",
                "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ],
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "missing",
              "comparisonStatus": "unknown"
            },
            "branchBinding": {
              "agentId": "case-missing",
              "hostRef": "SIM-CASE-HOST-case-missing",
              "sessionRef": "SIM-CASE-SESSION-case-missing",
              "attemptId": "AT-CASE-03",
              "assignmentId": "SIM-CASE-ASSIGNMENT-case-missing"
            }
          }
        ],
        "acceptances": [],
        "activity": {
          "state": "waiting-context"
        },
        "hostRef": "SIM-CASE-HOST-case-missing",
        "sessionRef": "SIM-CASE-SESSION-case-missing"
      }
    },
    {
      "id": "CASE-HASH-03",
      "title": "实际哈希不匹配，待核",
      "description": "登记值与实算值均有效但不同；即使存在验收记录，也不能显示已验收。",
      "agent": {
        "id": "case-mismatch",
        "name": "Kimi Code",
        "assignment": {
          "currentAttemptId": "AT-CASE-04",
          "id": "SIM-CASE-ASSIGNMENT-case-mismatch"
        },
        "receipts": [
          {
            "id": "R-CASE-04",
            "attemptId": "AT-CASE-04",
            "kind": "returned",
            "time": "2026-11-18T14:14:00+08:00",
            "summary": "回执登记哈希与实算哈希不同",
            "receiptHash": {
              "registeredSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "actualSha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a"
            },
            "artifacts": [
              {
                "id": "evidence",
                "name": "evidence.md",
                "sha256": "41bd0c97f25e6a8b1137f920cd4e8a7715d3bb248c90fe6d2a143b87c588ce9a",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ],
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "verified",
              "comparisonStatus": "mismatch"
            },
            "branchBinding": {
              "agentId": "case-mismatch",
              "hostRef": "SIM-CASE-HOST-case-mismatch",
              "sessionRef": "SIM-CASE-SESSION-case-mismatch",
              "attemptId": "AT-CASE-04",
              "assignmentId": "SIM-CASE-ASSIGNMENT-case-mismatch"
            }
          }
        ],
        "acceptances": [
          {
            "id": "CA-CASE-04",
            "attemptId": "AT-CASE-04",
            "receiptId": "R-CASE-04",
            "acceptedAt": "2026-11-18T14:15:00+08:00",
            "artifactHashes": {
              "evidence": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710"
            },
            "verificationState": "verified",
            "artifactIds": [
              "evidence"
            ],
            "branchBinding": {
              "agentId": "case-mismatch",
              "hostRef": "SIM-CASE-HOST-case-mismatch",
              "sessionRef": "SIM-CASE-SESSION-case-mismatch",
              "attemptId": "AT-CASE-04",
              "assignmentId": "SIM-CASE-ASSIGNMENT-case-mismatch"
            }
          }
        ],
        "activity": {
          "state": "waiting-context"
        },
        "hostRef": "SIM-CASE-HOST-case-mismatch",
        "sessionRef": "SIM-CASE-SESSION-case-mismatch"
      }
    }
  ],
  "exceptions": [
    {
      "id": "EX-D-02",
      "agentId": "dsh",
      "type": "ack-timeout",
      "title": "超时，停写待确认",
      "summary": "已超过确认阈值，但宿主和子任务停写证据尚未到齐。",
      "lastReceiptAt": "2026-11-18T14:23:58+08:00",
      "lastConfirmedAt": "2026-11-18T14:24:02+08:00",
      "timeoutAfterSeconds": 300,
      "stop": {
        "state": "unknown",
        "missingEvidence": [
          "宿主 stop 事件",
          "子任务 stop 事件",
          "pendingWrites=0 回读"
        ]
      },
      "nextAction": "回 DSH 原会话核对；看板不推断已停写"
    },
    {
      "id": "EX-D-05",
      "agentId": "dsh",
      "type": "ack-timeout",
      "title": "宿主及子任务已确认停写",
      "summary": "宿主与子任务均有停写事件，确认时间和 pendingWrites=0 可核对。",
      "lastReceiptAt": "2026-11-18T14:20:10+08:00",
      "lastConfirmedAt": "2026-11-18T14:20:12+08:00",
      "timeoutAfterSeconds": 300,
      "stop": {
        "state": "confirmed",
        "stoppedAt": "2026-11-18T14:26:01+08:00",
        "expectedSubtaskIds": [
          "DPI 核对"
        ],
        "pendingWritesEvidence": {
          "eventId": "READBACK-D-05",
          "checkedAt": "2026-11-18T14:26:02+08:00",
          "pendingWrites": 0,
          "hostRef": "SIM-DSH-HOST",
          "taskId": "DEMO-024",
          "attemptId": "AT-D-04",
          "sessionRef": "SIM-SESSION-DSH"
        },
        "host": {
          "eventId": "STOP-H-05",
          "stoppedAt": "2026-11-18T14:26:00+08:00",
          "hostRef": "SIM-DSH-HOST",
          "taskId": "DEMO-024",
          "attemptId": "AT-D-04",
          "sessionRef": "SIM-SESSION-DSH"
        },
        "subtasks": [
          {
            "id": "DPI 核对",
            "eventId": "STOP-S-05",
            "stoppedAt": "2026-11-18T14:26:01+08:00",
            "hostRef": "SIM-DSH-HOST",
            "taskId": "DEMO-024",
            "attemptId": "AT-D-04",
            "sessionRef": "SIM-SESSION-DSH"
          }
        ],
        "scope": {
          "hostRef": "SIM-DSH-HOST",
          "taskId": "DEMO-024",
          "attemptId": "AT-D-04",
          "sessionRef": "SIM-SESSION-DSH"
        }
      },
      "nextAction": "回 DSH 原会话处理恢复；看板不提供恢复按钮"
    }
  ],
  "extensionScenario": {
    "id": "LAYOUT-04",
    "title": "四卡布局样例",
    "description": "独立合成场景，用于验证更多参与者；真实试点仍只有三端。",
    "participantRefs": [
      "codex",
      "dsh",
      "kimi"
    ],
    "agents": [
      {
        "id": "extension",
        "name": "合成扩展端",
        "shortName": "E",
        "harness": "synthetic-extension",
        "syntheticExtension": true,
        "sessionTitle": "超长合成会话 | 排列换行、详情展开与键盘焦点验证 | 不接入真实试点",
        "role": "布局压力测试（非试点参与者）",
        "activity": {
          "state": "executing"
        },
        "assignment": {
          "id": "A-E-99",
          "currentAttemptId": "AT-E-99",
          "title": "验证长名称、排列换行、详情展开和键盘焦点",
          "stage": {
            "current": 2,
            "total": 4,
            "label": "布局检查"
          },
          "summary": "仅验证参与者列表扩展能力，不代表真实试点新增第四端。",
          "next": "保持合成状态，不进入 Codex 验收或合并链路"
        },
        "receipts": [
          {
            "id": "R-E-99",
            "attemptId": "AT-E-99",
            "kind": "returned",
            "time": "2026-11-18T14:30:30+08:00",
            "summary": "交回长文本与键盘焦点的合成布局证据",
            "receiptHash": {
              "registeredSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
              "actualSha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710"
            },
            "artifacts": [
              {
                "id": "layout-evidence",
                "name": "extended-agent-focus-evidence-with-a-long-name.md",
                "sha256": "9f2c7d38f4a1c0766b2d80a53c19fe448a6d912bb730f51c84d2ea67c05aa710",
                "verification": {
                  "registeredStatus": "verified",
                  "currentStatus": "verified",
                  "comparisonStatus": "match"
                }
              }
            ],
            "verification": {
              "registeredStatus": "verified",
              "currentStatus": "verified",
              "comparisonStatus": "match"
            },
            "branchBinding": {
              "agentId": "extension",
              "hostRef": "SIM-HOST-EXTENSION",
              "attemptId": "AT-E-99",
              "assignmentId": "A-E-99"
            }
          }
        ],
        "acceptances": [],
        "subagents": [
          {
            "name": "长名称子任务布局核对",
            "state": "executing"
          }
        ],
        "hostRef": "SIM-HOST-EXTENSION"
      }
    ]
  }
};
