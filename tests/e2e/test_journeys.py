from __future__ import annotations

from collections.abc import Callable

from playwright.sync_api import BrowserContext, Page, expect

from tests.e2e.conftest import Site, card, login, open_person, reveal
from tests.webhelpers import BOB, CAROL, DAVE, seed_draw

Ctx = Callable[..., BrowserContext]


def add(page: Page, title: str, url: str = "", note: str = "") -> None:
    form = page.locator("#my-list .panel__add")
    form.get_by_label("Titre").fill(title)
    form.get_by_label("Lien").fill(url)
    form.get_by_label("Note").fill(note)
    form.get_by_role("button", name="Ajouter à ma liste").click()


def test_full_journey_alice(site: Site, new_context: Ctx) -> None:
    page = new_context().new_page()
    login(page, site, "Alice")
    expect(page).to_have_url(f"{site.url}/draw/1")
    expect(page).to_have_title("Noel · Secret Santa")
    expect(page.get_by_role("heading", level=1)).to_contain_text("Tu offres à")

    # The gift is wrapped until touched, and stays unwrapped afterwards.
    wrap = page.get_by_role("button", name="Touche pour découvrir")
    expect(wrap).to_be_visible()
    wrap.click()
    expect(wrap).to_have_count(0)
    expect(page.locator(".hero__name")).to_have_text("Bob")
    page.reload()
    expect(page.locator(".hero__name")).to_be_visible()
    expect(page.get_by_role("button", name="Touche pour découvrir")).to_have_count(0)

    # Empty state, then validation, then add.
    expect(page.get_by_text("Ta liste est vide.")).to_be_visible()
    add(page, "")
    expect(page.get_by_text("Le titre est obligatoire.")).to_be_visible()
    expect(page.locator("#add-title")).to_be_focused()
    add(page, "Un livre", "https://example.com/livre", "Roman, poche")
    mine = page.locator("#my-list")
    expect(mine.get_by_role("heading", name="Un livre")).to_be_visible()
    expect(page.locator(".toast")).to_contain_text("ajouté")
    expect(page.locator("#my-count")).to_have_text("1")
    expect(mine.get_by_role("link", name="Voir le lien")).to_have_attribute(
        "href", "https://example.com/livre"
    )

    # Edit in place.
    item = card(mine, "Un livre")
    item.get_by_text("Modifier").click()
    item.get_by_label("Titre").fill("Deux livres")
    item.get_by_role("button", name="Enregistrer").click()
    expect(mine.get_by_role("heading", name="Deux livres")).to_be_visible()
    expect(page.locator("#my-count")).to_have_text("1")

    # Edit validation error stays inline.
    item = card(mine, "Deux livres")
    item.get_by_text("Modifier").click()
    item.get_by_label("Titre").fill("")
    item.get_by_role("button", name="Enregistrer").click()
    expect(item.get_by_text("Le titre est obligatoire.")).to_be_visible()

    # Delete, then undo.
    item = card(mine, "Deux livres")
    item.get_by_role("button", name="Supprimer").click()
    expect(mine.get_by_text("« Deux livres » supprimé")).to_be_visible()
    expect(page.locator("#my-count")).to_have_text("0")
    mine.get_by_role("button", name="Annuler").click()
    expect(mine.get_by_role("heading", name="Deux livres")).to_be_visible()
    expect(page.locator("#my-count")).to_have_text("1")

    # Others' lists: Bob (my recipient) is open and flagged.
    bob = page.locator("details.person").first
    expect(bob).to_contain_text("Bob")
    expect(bob).to_contain_text("Ta personne")
    expect(
        page.get_by_text("Pas encore d'idées. Tu peux lui demander discrètement…").first
    ).to_be_visible()


def test_undo_survives_a_reload_and_sits_at_the_end(site: Site, new_context: Ctx) -> None:
    page = new_context().new_page()
    login(page, site, "Alice")
    reveal(page)
    add(page, "Premier")
    expect(page.locator("#my-list").get_by_role("heading", name="Premier")).to_be_visible()
    add(page, "Second")
    expect(page.locator("#my-list").get_by_role("heading", name="Second")).to_be_visible()
    card(page.locator("#my-list"), "Premier").get_by_role("button", name="Supprimer").click()
    expect(page.locator("#my-list .tag--deleted")).to_be_visible()  # saved, before reloading
    page.reload()
    tags = page.locator("#my-list .tag-list > .tag")
    expect(tags).to_have_count(2)
    expect(tags.nth(0)).to_contain_text("Second")
    expect(tags.nth(1)).to_contain_text("« Premier » supprimé")
    expect(tags.nth(1)).not_to_contain_text("réserv")
    tags.nth(1).get_by_role("button", name="Annuler").click()
    expect(page.locator("#my-list").get_by_role("heading", name="Premier")).to_be_visible()


def test_coordination_between_browsers(site: Site, new_context: Ctx) -> None:
    alice, bob, carol = (new_context().new_page() for _ in range(3))
    for page, name in ((alice, "Alice"), (bob, "Bob"), (carol, "Carol")):
        login(page, site, name)
        reveal(page)

    add(carol, "Écharpe", note="Rouge ou verte")
    expect(carol.locator("#my-list").get_by_role("heading", name="Écharpe")).to_be_visible()

    # Alice claims it.
    alice.reload()
    carol_list = open_person(alice, "Carol")
    card(carol_list, "Écharpe").get_by_role("button", name="Je m'en occupe").click()
    expect(card(carol_list, "Écharpe")).to_contain_text("C'est moi qui l'offre")
    expect(alice.locator("#my-claims")).to_contain_text("Carol")
    expect(alice.locator("#my-claims")).to_contain_text("Écharpe")
    expect(alice.locator(".toast")).to_be_visible()

    # Bob sees it taken; Carol sees no trace.
    bob.reload()
    expect(card(open_person(bob, "Carol"), "Écharpe")).to_contain_text("Pris par Alice")
    expect(card(open_person(bob, "Carol"), "Écharpe").get_by_role("button")).to_have_count(0)
    carol.reload()
    mine = carol.locator("#my-list")
    expect(mine.get_by_role("heading", name="Écharpe")).to_be_visible()
    expect(mine).not_to_contain_text("Pris par")
    expect(mine).not_to_contain_text("Alice")
    expect(mine).not_to_contain_text("C'est moi qui l'offre")

    # Alice lets go; Bob takes over.
    card(carol_list, "Écharpe").get_by_role("button", name="Annuler").click()
    expect(card(carol_list, "Écharpe").get_by_role("button", name="Je m'en occupe")).to_be_visible()
    expect(alice.locator("#my-claims")).to_contain_text("Rien de réservé pour l'instant.")
    bob.reload()
    bob_view = card(open_person(bob, "Carol"), "Écharpe")
    expect(bob_view).not_to_contain_text("Pris par")
    bob_view.get_by_role("button", name="Je m'en occupe").click()
    expect(bob_view).to_contain_text("C'est moi qui l'offre")
    alice.reload()
    expect(card(open_person(alice, "Carol"), "Écharpe")).to_contain_text("Pris par Bob")


def test_claim_race_shows_message(site: Site, new_context: Ctx) -> None:
    alice, bob = (new_context().new_page() for _ in range(2))
    for page, name in ((alice, "Alice"), (bob, "Bob")):
        login(page, site, name)
        reveal(page)
    item = site.add_item("Carol", "Plaid")
    alice.reload()
    bob.reload()
    alice_card = card(open_person(alice, "Carol"), "Plaid")
    bob_card = card(open_person(bob, "Carol"), "Plaid")
    alice_card.get_by_role("button", name="Je m'en occupe").click()
    expect(alice_card).to_contain_text("C'est moi")
    bob_card.get_by_role("button", name="Je m'en occupe").click()
    expect(bob_card).to_contain_text("Pris par Alice")
    expect(bob.locator(".toast")).to_contain_text("Trop tard")
    assert item


def test_owner_deletes_claimed_item(site: Site, new_context: Ctx) -> None:
    alice, bob, carol = (new_context().new_page() for _ in range(3))
    for page, name in ((alice, "Alice"), (bob, "Bob"), (carol, "Carol")):
        login(page, site, name)
        reveal(page)
    add(carol, "Gants")
    expect(carol.locator("#my-list").get_by_role("heading", name="Gants")).to_be_visible()
    bob.reload()
    card(open_person(bob, "Carol"), "Gants").get_by_role("button", name="Je m'en occupe").click()
    expect(bob.locator("#my-claims")).to_contain_text("Gants")

    card(carol.locator("#my-list"), "Gants").get_by_role("button", name="Supprimer").click()
    expect(carol.locator("#my-list")).to_contain_text("« Gants » supprimé")

    bob.reload()
    claims = bob.locator("#my-claims")
    expect(claims).to_contain_text("Retiré par Carol après ta réservation")
    expect(open_person(bob, "Carol")).not_to_contain_text("Gants")
    alice.reload()
    expect(open_person(alice, "Carol")).not_to_contain_text("Gants")
    carol.reload()
    expect(carol.locator("#my-list").get_by_role("heading", name="Gants")).to_have_count(0)

    claims.get_by_role("button", name="Retirer de mes réservations").click()
    expect(bob.locator("#my-claims")).to_contain_text("Rien de réservé pour l'instant.")


def test_access_and_logout(site: Site, new_context: Ctx) -> None:
    seed_draw(site.db, "Autre", [BOB, CAROL, DAVE], {BOB: {CAROL}, CAROL: {DAVE}, DAVE: {BOB}})
    page = new_context().new_page()
    login(page, site, "Alice")
    reveal(page)

    # A draw I am not part of looks like any other missing page.
    response = page.goto("/draw/2")
    assert response is not None and response.status == 404
    expect(page.get_by_role("heading", name="Introuvable")).to_be_visible()

    # Magic links are single use.
    link = site.sender.last_link("alice@example.com")
    page.goto(link)
    # A dead link goes straight to the explanation: no confirmation step.
    expect(page.get_by_role("heading", name="Ce lien n'est plus valable")).to_be_visible()
    expect(page.get_by_role("button", name="Me connecter")).to_have_count(0)
    page.get_by_label("Ton adresse email").fill("alice@example.com")
    site.clock.advance(minutes=2)
    page.get_by_role("button", name="Recevoir un nouveau lien").click()
    expect(page.get_by_role("heading", name="Lien envoyé")).to_be_visible()

    # Logout: visible button, message, and Back shows nothing private.
    page.goto("/draw/1")
    expect(page.get_by_role("heading", level=1)).to_contain_text("Tu offres à")
    page.get_by_role("button", name="Se déconnecter").click()
    expect(page).to_have_url(f"{site.url}/login")
    expect(page.get_by_text("Tu es déconnecté·e. Tu peux fermer cet onglet.")).to_be_visible()
    page.go_back()
    expect(page).to_have_url(f"{site.url}/login")
    expect(page.get_by_text("Tu offres à")).to_have_count(0)
    page.goto("/draw/1")
    expect(page).to_have_url(f"{site.url}/login")


def test_shared_computer_logs_in_without_persistent_cookie(site: Site, new_context: Ctx) -> None:
    context = new_context()
    page = context.new_page()
    email = "alice@example.com"
    page.goto("/login")
    page.get_by_label("Ton adresse email").fill(email)
    page.get_by_role("button", name="Recevoir mon lien").click()
    page.goto(site.sender.last_link(email))
    expect(page.get_by_text("Connexion en tant que Alice")).to_be_visible()
    shared = page.get_by_label("Ordinateur partagé : ne pas rester connecté·e")
    expect(shared).not_to_be_checked()
    shared.check()
    page.get_by_role("button", name="Me connecter").click()
    expect(page.get_by_role("button", name="Se déconnecter")).to_be_visible()
    cookie = next(c for c in context.cookies() if c["name"] == "session")
    assert cookie["expires"] == -1  # session cookie: dies with the browser


def test_without_javascript(site: Site, new_context: Ctx) -> None:
    alice, bob, carol = (new_context(java_script_enabled=False).new_page() for _ in range(3))
    for page, name in ((alice, "Alice"), (bob, "Bob"), (carol, "Carol")):
        login(page, site, name)
    # No JS: nothing is wrapped.
    expect(alice.get_by_role("button", name="Touche pour découvrir")).to_have_count(0)
    expect(alice.locator(".hero__name")).to_have_text("Bob")

    add(alice, "")
    expect(alice.get_by_text("Le titre est obligatoire.")).to_be_visible()
    add(alice, "Un livre")
    mine = alice.locator("#my-list")
    expect(mine.get_by_role("heading", name="Un livre")).to_be_visible()
    expect(alice.get_by_text("C'est ajouté à ta liste.")).to_be_visible()
    expect(alice).to_have_url(f"{site.url}/draw/1#item-1")

    item = card(mine, "Un livre")
    item.get_by_text("Modifier").click()
    item.get_by_label("Titre").fill("Deux livres")
    item.get_by_role("button", name="Enregistrer").click()
    expect(mine.get_by_role("heading", name="Deux livres")).to_be_visible()

    card(mine, "Deux livres").get_by_role("button", name="Supprimer").click()
    # The undo is a tombstone in the list itself (no flash), and survives a reload.
    expect(mine.get_by_text("« Deux livres » supprimé")).to_be_visible()
    alice.reload()
    mine = alice.locator("#my-list")
    expect(mine.get_by_text("« Deux livres » supprimé")).to_be_visible()
    mine.get_by_role("button", name="Annuler").click()
    expect(mine.get_by_role("heading", name="Deux livres")).to_be_visible()

    add(carol, "Écharpe")
    expect(carol.locator("#my-list").get_by_role("heading", name="Écharpe")).to_be_visible()
    alice.reload()
    carol_list = open_person(alice, "Carol")
    card(carol_list, "Écharpe").get_by_role("button", name="Je m'en occupe").click()
    expect(card(open_person(alice, "Carol"), "Écharpe")).to_contain_text("C'est moi qui l'offre")
    bob.reload()
    expect(card(open_person(bob, "Carol"), "Écharpe")).to_contain_text("Pris par Alice")
    carol.reload()
    expect(carol.locator("#my-list")).not_to_contain_text("Pris par")
    card(open_person(alice, "Carol"), "Écharpe").get_by_role("button", name="Annuler").click()
    expect(card(open_person(alice, "Carol"), "Écharpe")).not_to_contain_text("C'est moi")
