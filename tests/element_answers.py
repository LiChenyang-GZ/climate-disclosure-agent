"""Build complete scripted submissions from a check and its test citations."""

from cda.checks.loader import default_check_set


def answers(check_id, evidence, *, partial=False, relief=None):
    result = []
    for element in default_check_set().get(check_id).elements:
        cited = bool(evidence) and not (partial and not result)
        relieved = cited and relief in element.reliefs
        result.append(
            {
                "id": element.id,
                "answer": "relief" if relieved else "present" if cited else "absent",
                "relief_id": relief if relieved else None,
                "note": None,
                "evidence": [{"unit_id": evidence[0]["unit_id"], "quote": evidence[0]["quote"]}]
                if cited
                else [],
            }
        )
    return result
