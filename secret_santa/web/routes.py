"""HTTP handlers: parse the request, call the domain, render. No SQL, no business rules."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from flask import (
    Blueprint,
    Response,
    flash,
    g,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask.typing import ResponseReturnValue
from werkzeug.exceptions import HTTPException, MethodNotAllowed
from werkzeug.routing import IntegerConverter
from werkzeug.wrappers.response import Response as WerkzeugResponse

from secret_santa import auth, wishlist
from secret_santa.emails import render_magic_link_email
from secret_santa.mailer import Contact
from secret_santa.store import MAX_ID, Item
from secret_santa.web.deps import get_db, now, runtime
from secret_santa.web.security import is_htmx, login_required

log = logging.getLogger(__name__)
bp = Blueprint("web", __name__)

LOGOUT_MESSAGE = "Tu es déconnecté·e. Tu peux fermer cet onglet."
GONE_MESSAGE = "Cet élément n'existe plus."
TOO_LATE_MESSAGE = "Trop tard pour annuler."


class IdConverter(IntegerConverter):
    """A database id: ids beyond SQLite's INTEGER range never match, so they are plain 404s."""

    def __init__(self, map: object) -> None:
        super().__init__(map, max=MAX_ID)  # type: ignore[arg-type]


def safe_url(url: str | None) -> str | None:
    """Only http(s) links are ever rendered as links."""
    return url if url and wishlist.is_http_url(url) else None


@dataclass
class FormState:
    values: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


def _uid() -> int:
    return int(g.user.id)


def _page(draw_id: int) -> wishlist.DrawPage:
    return wishlist.draw_page(get_db(), _uid(), draw_id, now())


def _token_minutes() -> int:
    return int(auth.TOKEN_TTL.total_seconds() // 60)


def _toast(resp: Response, message: str, kind: str = "success") -> Response:
    resp.headers["HX-Trigger"] = json.dumps({"toast": {"message": message, "kind": kind}})
    return resp


def _fragment(
    template: str, message: str, kind: str = "success", status: int = 200, **ctx: object
) -> Response:
    resp = make_response(render_template(template, **ctx), status)
    return _toast(resp, message, kind)


def _back_to_draw(draw_id: int, item_id: int | None = None) -> WerkzeugResponse:
    anchor = f"#item-{item_id}" if item_id is not None else ""
    return redirect(url_for("web.draw", draw_id=draw_id) + anchor)


def _form_values() -> dict[str, str]:
    return {k: request.form.get(k, "") for k in ("title", "url", "note")}


def _render_draw(
    draw_id: int,
    status: int = 200,
    add_form: FormState | None = None,
    edit_forms: dict[int, FormState] | None = None,
) -> Response:
    page = _page(draw_id)
    html = render_template(
        "draw.html",
        page=page,
        add_form=add_form or FormState(),
        edit_forms=edit_forms or {},
        title=page.draw.name,
    )
    return make_response(html, status)


# --- errors ----------------------------------------------------------------------------------


@bp.app_errorhandler(wishlist.NotFound)
@bp.app_errorhandler(404)
def not_found(_exc: Exception) -> ResponseReturnValue:
    return make_response(render_template("error.html", code=404, title="Page introuvable"), 404)


@bp.app_errorhandler(wishlist.Gone)
def gone(exc: wishlist.Gone) -> ResponseReturnValue:
    """A stale action on an item that is gone, from a draw the user is in."""
    if is_htmx():
        return not_found(exc)  # app.js reloads the page and says why
    flash(GONE_MESSAGE, "info")
    return redirect(url_for("web.draw", draw_id=exc.draw_id))


@bp.app_errorhandler(400)
def bad_request(_exc: Exception) -> ResponseReturnValue:
    return make_response(render_template("error.html", code=400, title="Requête invalide"), 400)


@bp.app_errorhandler(500)
def server_error(_exc: Exception) -> ResponseReturnValue:
    return make_response(render_template("error.html", code=500, title="Oups"), 500)


@bp.app_errorhandler(HTTPException)
def http_error(exc: HTTPException) -> ResponseReturnValue:
    """Any other HTTP error (405, 413, ...) gets the same styled page."""
    code = exc.code or 500
    resp = make_response(render_template("error.html", code=code, title="Erreur"), code)
    if isinstance(exc, MethodNotAllowed) and exc.valid_methods:
        resp.headers["Allow"] = ", ".join(exc.valid_methods)
    return resp


# --- login -----------------------------------------------------------------------------------


@bp.get("/login")
def login() -> ResponseReturnValue:
    return render_template("login.html", title="Connexion")


@bp.post("/login")
def request_link() -> ResponseReturnValue:
    email = request.form.get("email", "").strip()[:254]
    rt = runtime()
    issued = auth.issue_token(get_db(), email, now()) if email else None
    if issued is not None:
        base_url = rt.config.web.base_url
        # Built from the route, so the link can never drift from the URL map.
        link = base_url + url_for("web.login_confirm", token=issued.raw, _external=False)
        to = Contact(issued.person.name, issued.person.email)
        name, minutes, sender = issued.person.name, _token_minutes(), rt.sender

        def deliver() -> None:
            message = render_magic_link_email(
                name=name, link=link, base_url=base_url, valid_minutes=minutes
            )
            sender.send(to, message)

        # Delivery happens off the request: SMTP latency must neither block the worker nor tell
        # a known address from an unknown one. Failures are logged by the background runner.
        rt.spawn(deliver)
    session["login_email"] = email  # shown on the next page, kept out of the URL
    return redirect(url_for("web.login_sent"))


@bp.get("/login/sent")
def login_sent() -> ResponseReturnValue:
    email = session.get("login_email")
    return render_template(
        "login_sent.html",
        title="Lien envoyé",
        email=email if isinstance(email, str) else "",
        minutes=_token_minutes(),
    )


def _invalid_link() -> Response:
    return make_response(render_template("login_invalid.html", title="Lien expiré"), 400)


@bp.get("/login/<token>")
def login_confirm(token: str) -> ResponseReturnValue:
    # Never consumes the token: mail scanners prefetch GET links.
    try:
        person = auth.peek_token(get_db(), token, now())
    except auth.InvalidToken:
        return _invalid_link()
    return render_template("login_confirm.html", title="Connexion", token=token, person=person)


@bp.post("/login/<token>")
def login_redeem(token: str) -> ResponseReturnValue:
    try:
        person = auth.redeem_token(get_db(), token, now())
    except auth.InvalidToken:
        return _invalid_link()
    shared = request.form.get("shared") is not None
    session.clear()  # anti-fixation
    session["person_id"] = person.id
    session["epoch"] = person.session_epoch
    session.permanent = not shared
    return redirect(url_for("web.home"))


@bp.post("/logout")
def logout() -> ResponseReturnValue:
    if g.user is not None:
        auth.end_all_sessions(get_db(), _uid())  # every device, not just this one
    session.clear()
    flash(LOGOUT_MESSAGE, "info")
    resp = redirect(url_for("web.login"))
    # Only the cache: "storage" would also wipe the per-person reveal flag kept in localStorage.
    resp.headers["Clear-Site-Data"] = '"cache"'
    return resp


# --- draws -----------------------------------------------------------------------------------


@bp.get("/")
@login_required
def home() -> ResponseReturnValue:
    draws = wishlist.my_draw_summaries(get_db(), _uid())
    if len(draws) == 1:
        return redirect(url_for("web.draw", draw_id=draws[0][0].id))
    return render_template("draws.html", draws=draws, title="Mes tirages")


@bp.get("/draw/<id:draw_id>")
@login_required
def draw(draw_id: int) -> ResponseReturnValue:
    return _render_draw(draw_id)


# --- my items --------------------------------------------------------------------------------


@bp.post("/draw/<id:draw_id>/items")
@login_required
def add_item(draw_id: int) -> ResponseReturnValue:
    values = _form_values()
    try:
        data = wishlist.validate_item(values["title"], values["url"], values["note"])
    except wishlist.ValidationError as exc:
        form = FormState(values, exc.errors)
        if is_htmx():
            page = _page(draw_id)
            return make_response(
                render_template("partials/my_list.html", page=page, add_form=form, edit_forms={}),
                422,
            )
        return _render_draw(draw_id, 422, add_form=form)
    item = wishlist.add_item(get_db(), _uid(), draw_id, data, now())
    message = "C'est ajouté à ta liste."
    if is_htmx():
        page = _page(draw_id)
        return _fragment(
            "partials/my_list.html",
            message,
            page=page,
            add_form=FormState(),
            edit_forms={},
            new_item_id=item.id,
        )
    flash(message, "success")
    return _back_to_draw(draw_id, item.id)


@bp.post("/items/<id:item_id>/edit")
@login_required
def edit_item(item_id: int) -> ResponseReturnValue:
    values = _form_values()
    try:
        current = wishlist.own_item(get_db(), _uid(), item_id)  # 404 unless mine
    except wishlist.Gone as exc:
        if not is_htmx():
            raise
        # Deleted in another tab: keep what was typed instead of reloading the page.
        return _edit_of_gone_item(exc, values)
    try:
        data = wishlist.validate_item(values["title"], values["url"], values["note"])
    except wishlist.ValidationError as exc:
        form = FormState(values, exc.errors)
        if is_htmx():
            return make_response(
                render_template("partials/item_mine.html", item=current, form=form), 422
            )
        return _render_draw(current.draw_id, 422, edit_forms={item_id: form})
    item = wishlist.edit_item(get_db(), _uid(), item_id, data)
    message = "Modifications enregistrées."
    if is_htmx():
        return _fragment("partials/item_mine.html", message, item=item, form=None)
    flash(message, "success")
    return _back_to_draw(item.draw_id, item.id)


def _edit_of_gone_item(exc: wishlist.Gone, values: dict[str, str]) -> Response:
    return make_response(
        render_template(
            "partials/item_edit_gone.html",
            item_id=exc.item_id,
            form=FormState(values),
            can_undo=wishlist.can_undo(exc.deleted_at, now()),
        ),
        422,  # app.js swaps 422 responses in
    )


@bp.post("/items/<id:item_id>/delete")
@login_required
def delete_item(item_id: int) -> ResponseReturnValue:
    item = wishlist.delete_item(get_db(), _uid(), item_id, now())
    if is_htmx():
        page = _page(item.draw_id)
        return _fragment(
            "partials/item_deleted.html", "Supprimé de ta liste.", item=item, page=page
        )
    return _back_to_draw(item.draw_id, item.id)  # the tombstone has the item's anchor


@bp.post("/items/<id:item_id>/restore")
@login_required
def restore_item(item_id: int) -> ResponseReturnValue:
    try:
        item = wishlist.restore_item(get_db(), _uid(), item_id, now())
    except wishlist.Gone:
        if not is_htmx():
            raise
        # The tombstone is stale: drop it.
        return _toast(make_response("", 200), TOO_LATE_MESSAGE, "error")
    message = "C'est de retour dans ta liste."
    if is_htmx():
        page = _page(item.draw_id)
        return _fragment("partials/item_restored.html", message, item=item, page=page)
    flash(message, "success")
    return _back_to_draw(item.draw_id, item.id)


# --- claims ----------------------------------------------------------------------------------


def _claim_fragment(item: Item, message: str, kind: str = "success") -> Response:
    """The affected card (or the reservations list) plus out-of-band refreshes of the others."""
    page = _page(item.draw_id)
    view = None
    if item.deleted_at is None:
        view = wishlist.other_item_view(get_db(), _uid(), item.id)
    return _fragment(
        "partials/claim_response.html",
        message,
        kind,
        page=page,
        view=view,
        item=item,
        from_claims=request.headers.get("HX-Target") == "my-claims",
    )


@bp.post("/items/<id:item_id>/claim")
@login_required
def claim_item(item_id: int) -> ResponseReturnValue:
    try:
        item = wishlist.claim(get_db(), _uid(), item_id, now())
    except wishlist.AlreadyClaimed:
        item = wishlist.other_item_view(get_db(), _uid(), item_id).item
        message = "Trop tard, quelqu'un s'en occupe déjà."
        if is_htmx():
            return _claim_fragment(item, message, "error")
        flash(message, "error")
        return _back_to_draw(item.draw_id, item.id)
    message = "C'est noté, tu t'en occupes !"
    if is_htmx():
        return _claim_fragment(item, message)
    flash(message, "success")
    return _back_to_draw(item.draw_id, item.id)


@bp.post("/items/<id:item_id>/unclaim")
@login_required
def unclaim_item(item_id: int) -> ResponseReturnValue:
    item = wishlist.unclaim(get_db(), _uid(), item_id)
    message = "Tu ne t'en occupes plus."
    if is_htmx():
        return _claim_fragment(item, message)
    flash(message, "success")
    return _back_to_draw(item.draw_id, item.id if item.deleted_at is None else None)


__all__ = ["bp", "safe_url"]
