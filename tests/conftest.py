"""返回结构与语义提取接口一致的离线样本。"""

import json

import pytest


@pytest.fixture
def semantic_json():
    def build(*facts):
        return json.dumps(
            {
                "candidates": [
                    {
                        "subject": "self",
                        "certainty": "confirmed",
                        "duration": "long_term",
                        "should_save": True,
                        "evidence": quote,
                        "values": values,
                    }
                    for quote, values in facts
                ]
            },
            ensure_ascii=False,
        )

    return build


@pytest.fixture
def decision_json(semantic_json):
    """模拟提议新增或替换的模型，默认用对应的整句作更正引文。"""

    def build(*facts, decisions=None):
        payload = json.loads(semantic_json(*facts))
        evidence = {key: quote for quote, values in facts for key in values}
        if decisions is None:
            decisions = {key: {"missing": "ADD", "different": "UPDATE"} for key in evidence}
        payload["decisions"] = {}
        for key, plan in decisions.items():
            decision = dict(plan)
            if decision["different"] == "UPDATE":
                decision.setdefault("change_evidence", evidence[key])
            payload["decisions"][key] = decision
        return json.dumps(payload, ensure_ascii=False)

    return build
