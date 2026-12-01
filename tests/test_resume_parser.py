import asyncio
from io import BytesIO

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.ai import resume_parser
from app.models.resume import Resume
from app.models.resume_schema import ResumeData
from app.models.users import User


def use_model_output(monkeypatch, output, *, rejection=False):
    def respond(messages, info):
        tool = info.output_tools[1 if rejection else 0]
        return ModelResponse(parts=[ToolCallPart(tool.name, output)])

    agent = Agent(
        FunctionModel(respond),
        output_type=[ResumeData, resume_parser.ResumeRejection],
    )
    monkeypatch.setattr(resume_parser, "_get_agent", lambda: agent)


def test_valid_resume_preserves_work_and_infers_end_date(monkeypatch):
    use_model_output(
        monkeypatch,
        {
            "basics": {"name": "Ada Lovelace"},
            "work": [
                {"employer_name": "Acme", "position": "Engineer", "start_date": "2020"},
                {
                    "employer_name": "Beta",
                    "position": "Developer",
                    "start_date": "2015",
                },
            ],
        },
    )

    result = asyncio.run(
        resume_parser.parse_resume_text(
            "Ada Lovelace\nEngineer at Acme\nDeveloper at Beta"
        )
    )

    assert isinstance(result, ResumeData)
    assert result.work[1].end_date == result.work[0].start_date


@pytest.mark.parametrize(
    ("output", "text"),
    [
        ({"basics": {"name": "Ada"}, "work": []}, "Ada has no work history"),
        (
            {
                "basics": {"name": "Ada"},
                "work": [{"employer_name": "Unknown", "position": "Unknown"}],
            },
            "Ada has no work history",
        ),
        (
            {
                "basics": {"name": "Ada"},
                "work": [{"employer_name": "Unknown", "position": "Engineer"}],
            },
            "Ada: Unknown employer, Engineer",
        ),
        (
            {
                "basics": {"name": "Ada"},
                "work": [{"employer_name": "Acme", "position": "Engineer"}],
            },
            "Ada worked at Acme",
        ),
        (
            {"basics": {"name": "Ada"}, "work": [{"employer_name": "Acme"}]},
            "Ada worked at Acme",
        ),
    ],
)
def test_invalid_or_unverifiable_work_is_rejected(monkeypatch, output, text):
    use_model_output(monkeypatch, output)

    result = asyncio.run(resume_parser.parse_resume_text(text))

    assert result == resume_parser._INVALID_RESUME


@pytest.mark.parametrize(
    "reason", ["not_a_resume", "no_work_experience", "missing_required_fields"]
)
def test_model_can_reject_invalid_document(monkeypatch, reason):
    use_model_output(monkeypatch, {"reason": reason}, rejection=True)

    assert asyncio.run(resume_parser.parse_resume_text("not a resume")) == (
        resume_parser._INVALID_RESUME
    )


@pytest.mark.parametrize("valid", [False, True])
def test_upload_only_saves_valid_resume(app, client, db, tmp_path, monkeypatch, valid):
    app.config["UPLOAD_FOLDER"] = tmp_path
    user = User(
        google_sub="resume-test",
        email="ada@example.com",
        email_verified=True,
        name="Ada",
    )
    db.session.add(user)
    db.session.commit()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True

    monkeypatch.setattr(
        "app.routes.resume_routes.extract_text",
        lambda **kwargs: "Ada Lovelace\nEngineer at Acme",
    )
    use_model_output(
        monkeypatch,
        {
            "basics": {"name": "Ada Lovelace"},
            "work": [{"employer_name": "Acme", "position": "Engineer"}]
            if valid
            else [],
        },
    )

    response = client.post(
        "/resume/upload",
        data={"resume_file": (BytesIO(b"document"), "resume.pdf")},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert db.session.query(Resume).count() == int(valid)
    assert (tmp_path / "resume.pdf").exists() is valid
    if not valid:
        assert "at least one work experience" in response.text
