"""
Copyright 2019-2026 CivicActions, Inc. See the README file at the top-level
directory of this distribution and at https://github.com/CivicActions/flask-basics#license.
"""

from pathlib import Path

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
    abort,
)
from flask_login import login_required, current_user
from lcat_calc import DEFAULT_CATALOG
from pydantic import ValidationError
from werkzeug.utils import secure_filename
from urllib.parse import urlparse

from app.ai.resume_parser import parse_resume_text
from app.extensions import dbase
from app.forms.resume_edit_form import ResumeEditForm
from app.forms.resume_form import ResumeForm
from app.models.resume import Resume
from app.models.resume_schema import ResumeData
from app.services.lcat_service import derive_lcats, get_catalogs
from app.utils.file_parser import extract_text


bp = Blueprint("resume", __name__, url_prefix="/resume")


ALLOWED_EXTENSIONS = {".pdf", ".docx"}


def allowed_file(filename: str) -> bool:
    return Path(filename).suffix in ALLOWED_EXTENSIONS


def _get_owned_resume(resume_id: int) -> Resume:
    resume_data = dbase.session.get(Resume, resume_id)
    if not resume_data or resume_data.user_id != current_user.id:
        abort(404, "Resume not found")
    return resume_data


def _render_edit(form: ResumeEditForm, resume_id: int):
    return render_template(
        "pages/resume_edit.html",
        form=form,
        resume_id=resume_id,
        job_categories=get_catalogs().all_categories(),
    )


def safe_back(fallback="main.index"):
    ref = request.referrer
    if ref and urlparse(ref).netloc == request.host:
        return redirect(ref)
    return redirect(url_for(fallback))


@bp.post("/upload")
@login_required
def process_resume():
    form = ResumeForm()

    if form.validate_on_submit():
        if "resume_file" not in request.files:
            flash("No file in request.", "error")
            return redirect(request.url)

        file = form.resume_file.data

        if not file.filename:
            flash("No selected file", "error")
            return redirect(request.url)

        if not allowed_file(file.filename):
            flash(f"Invalid file type: {Path(file.filename).suffix}", "error")
            return redirect(request.url)

        filename = secure_filename(file.filename)
        read_file = file.read()
        file_text = extract_text(filename=filename, data=read_file)
        parsed_resume: ResumeData | str = current_app.ensure_sync(parse_resume_text)(
            file_text
        )
        if isinstance(parsed_resume, ResumeData):
            file.seek(0)
            file.save(current_app.config["UPLOAD_FOLDER"] / filename)
            new_resume = Resume(
                user_id=current_user.id,
                filename=filename,
                raw_data=parsed_resume.model_dump(),
            )
            dbase.session.add(new_resume)
            dbase.session.commit()
            return redirect(url_for("resume.resume", resume_id=new_resume.id))
        else:
            flash(parsed_resume, "error")
    return redirect(url_for("resume.upload_resume"))


@bp.get("/upload")
@login_required
def upload_resume():
    form = ResumeForm()
    return render_template("pages/upload.html", form=form)


@bp.route("/<resume_id>")
@login_required
def resume(resume_id: int):
    resume_data = _get_owned_resume(resume_id)
    if not resume_data:
        abort(404, "Resume not found")
    no_categories: list[str] = []
    for experience in resume_data.raw_data.get("work", []):
        if not experience.get("categories", []):
            no_categories.append(
                f"{experience.get('position', '')} at {experience.get('employer_name', 'UNKNOWN')}"
            )
    if no_categories:
        flash(
            "Categories are required in order to calculate the LCATS."
            f"Categories missing for:\n\n {'\n'.join(no_categories)}. ",
            "warning",
        )
    return render_template(
        "pages/resume.html", rid=resume_id, resume=resume_data.raw_data
    )


@bp.get("/<int:resume_id>/edit")
@login_required
def resume_edit(resume_id: int):
    resume_data = _get_owned_resume(resume_id)
    for experience in resume_data.raw_data.get("work", []):
        if not experience.get("categories", []):
            flash(
                f"No categories for {experience.get('position')} at {experience.get('employer_name')}",
                "warning",
            )

    form = ResumeEditForm.from_resume(resume_data.raw_data)
    return _render_edit(form, resume_id)


@bp.post("/<int:resume_id>/edit")
@login_required
def resume_edit_process(resume_id: int):
    resume_data = _get_owned_resume(resume_id)
    form = ResumeEditForm()
    if form.validate_on_submit():
        try:
            resume_data.raw_data = form.to_resume_data().model_dump()
        except ValidationError:
            flash("Some entries are incomplete (e.g. job categories).", "error")
        else:
            dbase.session.commit()
            flash("Resume updated.", "success")
            return redirect(url_for("resume.resume", resume_id=resume_id))
    return _render_edit(form, resume_id)


@bp.route("/lcats/<resume_id>", methods=["GET"])
@login_required
def get_lcats(resume_id: int):
    resume_data = _get_owned_resume(resume_id)
    resume_obj = ResumeData(**resume_data.raw_data)
    needs_categories: bool = False
    for work in resume_obj.work:
        if not work.categories:
            flash(
                f"No categories for {work.position} at {work.employer_name}",
                "warning",
            )
            needs_categories = True

    if needs_categories:
        return safe_back()

    catalog = request.args.get("catalog", DEFAULT_CATALOG)
    if catalog not in get_catalogs().names():
        abort(404, "Catalog not found")

    lcats = derive_lcats(resume=resume_obj, catalog=catalog)
    # Reassign rather than mutate so SQLAlchemy sees the JSON change.
    current_user.lcat_results = {
        **(current_user.lcat_results or {}),
        catalog: lcats,
    }
    dbase.session.commit()
    flash(f"Found {len(lcats)} LCATs in the {catalog} catalog.", "success")
    return redirect(url_for("user.user_page"))
