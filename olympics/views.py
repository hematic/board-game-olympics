from django import forms
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from . import bgg, competition
from .forms import (
    AccountCreationForm,
    AccountEditForm,
    BallotForm,
    BGGSearchForm,
    DefaultScoringForm,
    EditionForm,
    GameForm,
    NominationTrackingForm,
    ResultsForm,
    ScoringForm,
    WikidataGameForm,
)
from .models import Competitor, Edition, Game, Member, Nomination, Result, Voter

Phase = Edition.Phase

SCORING_PRESETS = [
    ("Winner takes all (10)", "winner", "10"),
    ("Placement (10, 6, 3)", "placement", "10, 6, 3"),
    ("Placement (10, 6, 3, 1)", "placement", "10, 6, 3, 1"),
    ("Placement (5, 3, 1)", "placement", "5, 3, 1"),
]


def organizer(request):
    if not request.member.is_organizer:
        raise PermissionDenied


def get_edition(request, year):
    edition = get_object_or_404(Edition, year=year)
    if edition.phase == Phase.DRAFT and not request.member.is_organizer:
        raise Http404
    return edition


def build_form(fields, data=None, initial=None):
    form = forms.Form(data, initial=initial)
    form.fields.update(fields)
    return form


def form_page(request, title, form, **context):
    return render(request, "olympics/form.html", {"title": title, "form": form, **context})


@require_safe
def home(request: HttpRequest) -> HttpResponse:
    editions = list(Edition.objects.all())
    if not request.member.is_organizer:
        editions = [edition for edition in editions if edition.phase != Phase.DRAFT]
    open_ballot = None
    for edition in editions:
        if edition.phase == Phase.OPEN:
            voter = edition.voter_set.filter(member=request.member).first()
            if voter is not None:
                open_ballot = (edition, voter.ranking is not None)
                break
    return render(request, "olympics/home.html", {
        "organizer": request.member.is_organizer,
        "member_name": str(request.member),
        "editions": editions,
        "open_ballot": open_ballot,
    })


@login_not_required
@require_safe
def health(request: HttpRequest) -> HttpResponse:
    return HttpResponse("ok\n", content_type="text/plain")


@require_safe
def accounts(request):
    organizer(request)
    return render(request, "olympics/accounts.html", {
        "accounts": Member.objects.filter(user__isnull=False).select_related("user").order_by("display_name", "pk"),
    })


@require_http_methods(["GET", "POST"])
@transaction.atomic
def create_account(request):
    organizer(request)
    form = AccountCreationForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        existing = form.cleaned_data["existing_member"]
        user = form.save()
        name = form.cleaned_data["display_name"]
        if existing is None:
            Member.objects.create(user=user, issuer="local", subject=str(user.pk), display_name=name or user.username)
        else:
            existing.user = user
            existing.display_name = name or existing.display_name or user.username
            existing.save(update_fields=["user", "display_name"])
        return redirect("accounts")
    return form_page(request, "Create account", form)


@require_http_methods(["GET", "POST"])
def edit_account(request, pk):
    organizer(request)
    member = get_object_or_404(Member.objects.select_related("user"), user_id=pk)
    user = member.user
    form = AccountEditForm(
        request.POST if request.method == "POST" else None,
        initial={"display_name": member.display_name or user.username, "is_active": user.is_active},
    )
    if user.is_superuser:
        form.fields["is_active"].disabled = True
        form.fields["is_active"].help_text = "Organizer accounts cannot be deactivated here."
    if form.is_valid():
        member.display_name = form.cleaned_data["display_name"].strip()
        member.save(update_fields=["display_name"])
        if not user.is_superuser:
            user.is_active = form.cleaned_data["is_active"]
            user.save(update_fields=["is_active"])
        return redirect("accounts")
    return form_page(request, f"Edit account: {user.username}", form)


@require_http_methods(["GET", "POST"])
def reset_account_password(request, pk):
    organizer(request)
    user = get_object_or_404(User, pk=pk, is_superuser=False)
    form = SetPasswordForm(user, request.POST if request.method == "POST" else None)
    if form.is_valid():
        form.save()
        return redirect("accounts")
    return form_page(request, f"Reset password for {user.username}", form)


@require_http_methods(["GET", "POST"])
def create_edition(request):
    organizer(request)
    form = EditionForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        return redirect("edition", year=form.save().year)
    return form_page(request, "New edition", form)


@require_http_methods(["GET", "HEAD", "POST"])
def edition_page(request, year):
    if request.method == "POST":
        # Serialize ballot writes with closing the vote.
        with transaction.atomic():
            return render_edition(request, year)
    return render_edition(request, year)


def render_edition(request, year):
    edition = get_edition(request, year)
    is_organizer = request.member.is_organizer
    revealed = not edition.historical and edition.phase in {Phase.CUTOFF, Phase.PLAY, Phase.ARCHIVED}
    games = list(edition.nomination_set.select_related("game", "edition").prefetch_related(
        "result_set__competitor"
    ))
    if revealed:
        games.sort(key=lambda game: (game.total_votes, game.vote_breakdown), reverse=True)
    voter = None
    if edition.phase == Phase.OPEN:
        voter = edition.voter_set.filter(member=request.member).first()
    if request.method == "POST" and voter is None:
        raise Http404("Voting is not available.")
    ballot_form = None
    if voter is not None:
        ballot_form = BallotForm(
            games, edition.slots, voter.ranking,
            request.POST if request.method == "POST" else None,
        )
        if ballot_form.is_valid():
            voter.ranking = ballot_form.ranking
            voter.save(update_fields=["ranking"])
            return redirect(f"{request.path}#ballot")
    standings = competition.standings(edition)
    scored_games, scoreboard_rows = (
        competition.standings_breakdown(edition)
        if edition.phase in {Phase.PLAY, Phase.ARCHIVED}
        else ([], [])
    )
    lineup = [game for game in games if game.selected]
    games_scored = sum(game.scored for game in lineup)
    remaining = [
        game for game in lineup if not game.scored
    ] if edition.phase == Phase.PLAY and not edition.historical else []
    configured = [game for game in remaining if game.awards]
    unconfigured = [game.title for game in remaining if not game.awards]
    points_left = sum(max(game.awards[:len(standings)], default=0) for game in configured)
    game_rows = [
        (game, ballot_form[ballot_form.field_name(game.pk)] if ballot_form is not None else None)
        for game in games
    ]
    selected_rows = [row for row in game_rows if row[0].selected]
    unselected_rows = [row for row in game_rows if not row[0].selected]
    leader_points = standings[0][2] if standings else 0
    return render(request, "olympics/edition.html", {
        "edition": edition,
        "organizer": is_organizer,
        "game_rows": game_rows,
        "selected_rows": selected_rows,
        "unselected_rows": unselected_rows,
        "ballot_form": ballot_form,
        "not_on_roster": edition.phase == Phase.OPEN and voter is None,
        "has_saved_ballot": voter is not None and voter.ranking is not None,
        "no_ballots": revealed and (not games or not games[0].total_votes),
        "revealed": revealed,
        "ballots": competition.revealed_ballots(edition) if revealed else [],
        "turnout": competition.turnout(edition) if is_organizer and edition.phase == Phase.OPEN else None,
        "eligible": edition.voter_set.count() if is_organizer else None,
        "standings": standings,
        "scored_games": scored_games,
        "scoreboard_rows": scoreboard_rows,
        "lineup_size": len(lineup),
        "games_scored": games_scored,
        "scenario_games": configured,
        "scenario_unconfigured": unconfigured,
        "scenario_points_left": points_left,
        "scenario_leader_points": leader_points,
        "scenario_places": range(1, len(standings) + 1),
        "scenario_rows": [
            (rank, name, total, total + points_left) for rank, name, total in standings
        ] if remaining else [],
    })


@require_http_methods(["GET", "POST"])
@transaction.atomic
def manage_edition(request, year, action):
    organizer(request)
    edition = get_edition(request, year)
    data = request.POST if request.method == "POST" else None
    nominees = edition.nomination_set.all()
    extra = {}
    hint = ""
    if action == "delete":
        form = build_form({
            "confirmation": forms.CharField(label=f"Type {year} to confirm", max_length=len(str(year))),
        }, data)
        if form.is_valid():
            if form.cleaned_data["confirmation"] != str(year):
                form.add_error("confirmation", f"Enter {year} to delete this edition.")
            else:
                # Results protect competitors, so delete this edition's results before cascading.
                Result.objects.filter(nomination__edition=edition).delete()
                edition.delete()
                return redirect("home")
        return form_page(
            request, f"Delete the {year} Olympics", form, edition=edition,
            hint="This permanently deletes this edition's ballots, lineup, competitors, and results. "
                 "The game catalog, accounts, and other years are kept.",
            submit_label=f"Delete {year}",
        )
    elif edition.phase == Phase.DRAFT and action == "setup":
        form = build_form({
            "slots": forms.IntegerField(min_value=1, max_value=50),
            "history_notes": forms.CharField(required=False, widget=forms.Textarea),
        }, data, {"slots": edition.slots, "history_notes": edition.history_notes})
        if form.is_valid():
            edition.slots = form.cleaned_data["slots"]
            edition.history_notes = form.cleaned_data["history_notes"]
            edition.save(update_fields=["slots", "history_notes"])
    elif edition.phase != Phase.ARCHIVED and action == "default-scoring":
        hint = "Sets the default scoring rule for newly nominated games in this edition."
        extra["presets"] = SCORING_PRESETS
        form = DefaultScoringForm(data, initial={
            "mode": edition.default_scoring_mode or Nomination.Scoring.PLACEMENT,
            "awards": ", ".join(map(str, edition.default_awards)),
            "apply_to_unconfigured": True,
        })
        if form.is_valid():
            edition.default_scoring_mode = form.cleaned_data["mode"]
            edition.default_awards = form.cleaned_data["awards"]
            edition.save(update_fields=["default_scoring_mode", "default_awards"])
            if form.cleaned_data["apply_to_unconfigured"]:
                nominees.filter(awards=[]).update(
                    mode=edition.default_scoring_mode,
                    awards=edition.default_awards,
                )
    elif edition.phase == Phase.DRAFT and action == "voters" and not edition.historical:
        form = build_form({
            "members": forms.ModelMultipleChoiceField(
                Member.objects.filter(user__is_active=True).order_by("display_name", "pk"),
                widget=forms.CheckboxSelectMultiple, required=False,
                help_text="Create accounts first, then choose which members can vote.",
            ),
        }, data, {"members": list(edition.voters.values_list("pk", flat=True))})
        if form.is_valid():
            edition.voter_set.all().delete()
            Voter.objects.bulk_create([
                Voter(edition=edition, member=member, name=str(member))
                for member in form.cleaned_data["members"]
            ])
    elif edition.phase == Phase.OPEN and action == "voters" and not edition.historical:
        existing_voters = list(edition.voter_set.order_by("name", "pk"))
        existing_ids = [voter.member_id for voter in existing_voters]
        extra["voter_status"] = [(voter.name, voter.ranking is not None) for voter in existing_voters]
        available = Member.objects.filter(user__is_active=True).exclude(pk__in=existing_ids).order_by("display_name", "pk")
        hint = "Existing voters and ballots are preserved. Add any late voters below."
        form = build_form({
            "members": forms.ModelMultipleChoiceField(
                available,
                widget=forms.CheckboxSelectMultiple, required=False,
                label="Add late voters",
                help_text="Only active accounts not already on the roster are listed." if available.exists()
                          else "All active accounts are already on the voter roster.",
            ),
        }, data)
        if form.is_valid():
            Voter.objects.bulk_create([
                Voter(edition=edition, member=member, name=str(member))
                for member in form.cleaned_data["members"]
            ])
    elif edition.phase == Phase.DRAFT and action == "competitors":
        form = build_form({
            "names": forms.CharField(widget=forms.Textarea, max_length=10000, help_text="One name per line."),
        }, data, {"names": "\n".join(edition.competitor_set.values_list("name", flat=True))})
        if form.is_valid():
            names = [name.strip() for name in form.cleaned_data["names"].splitlines() if name.strip()]
            if not names or len(names) != len(set(names)) or any(len(name) > 255 for name in names):
                form.add_error("names", "Enter distinct names, each at most 255 characters.")
            else:
                edition.competitor_set.all().delete()
                Competitor.objects.bulk_create([Competitor(edition=edition, name=name) for name in names])
    elif edition.phase in {Phase.OPEN, Phase.PLAY} and action == "competitors":
        existing_names = list(edition.competitor_set.values_list("name", flat=True))
        hint = f"Existing competitors ({', '.join(existing_names)}) are kept. Enter additional names to add."
        form = build_form({
            "names": forms.CharField(
                label="Add competitors", widget=forms.Textarea, max_length=10000,
                help_text="One new name per line.",
            ),
        }, data)
        if form.is_valid():
            names = [name.strip() for name in form.cleaned_data["names"].splitlines() if name.strip()]
            existing_set = set(existing_names)
            if (
                not names
                or len(names) != len(set(names))
                or any(name in existing_set for name in names)
                or any(len(name) > 255 for name in names)
            ):
                form.add_error("names", "Enter distinct new names not already listed, each at most 255 characters.")
            else:
                Competitor.objects.bulk_create([Competitor(edition=edition, name=name) for name in names])
    elif edition.phase == Phase.DRAFT and action == "nominees":
        extra["filter_checkboxes"] = True
        form = build_form({
            "games": forms.ModelMultipleChoiceField(Game.objects.all(), widget=forms.CheckboxSelectMultiple,
                                                    required=False),
        }, data, {"games": list(nominees.values_list("game_id", flat=True))})
        if form.is_valid():
            games = list(form.cleaned_data["games"])
            nominees.exclude(game__in=games).delete()
            default_scoring = (
                {"mode": edition.default_scoring_mode, "awards": list(edition.default_awards)}
                if edition.default_scoring_mode and edition.default_awards
                else {}
            )
            for game in games:
                edition.nomination_set.get_or_create(
                    game=game,
                    defaults={"title": str(game), "selected": edition.historical, **default_scoring},
                )
    elif edition.phase == Phase.DRAFT and action == "start":
        label = "Lock the historical lineup" if edition.historical else "Open voting"
        form = build_form({}, data)
        if form.is_valid():
            if not nominees.exists() or not edition.competitor_set.exists() or (
                not edition.historical and not edition.voters.exists()
            ):
                form.add_error(None, "Set the lineup and competitors, plus eligible voters for a live edition.")
            else:
                edition.phase = Phase.PLAY if edition.historical else Phase.OPEN
                edition.save(update_fields=["phase"])
        action = label
    elif edition.phase == Phase.OPEN and action == "close":
        pending = list(edition.voter_set.filter(ranking__isnull=True).order_by("name", "pk").values_list("name", flat=True))
        extra["pending_voters"] = pending
        extra["turnout_summary"] = f"{competition.turnout(edition)} / {edition.voter_set.count()}"
        hint = "Closing is final. All signed-in members will be able to see the named ballots."
        form = build_form({}, data)
        if form.is_valid():
            competition.close_voting(edition)
    elif edition.phase == Phase.CUTOFF and action == "cutoff":
        needed = edition.slots - nominees.filter(selected=True).count()
        tied = nominees.filter(cutoff_tied=True)
        form = build_form({
            "games": forms.ModelMultipleChoiceField(
                tied, widget=forms.CheckboxSelectMultiple, label=f"Choose exactly {needed}"
            ),
            "reason": forms.CharField(widget=forms.Textarea, max_length=2000),
        }, data)
        if form.is_valid():
            games = form.cleaned_data["games"]
            if len(games) != needed:
                form.add_error("games", f"Choose exactly {needed} games.")
            else:
                tied.filter(pk__in=[game.pk for game in games]).update(selected=True)
                edition.cutoff_reason = form.cleaned_data["reason"]
                edition.phase = Phase.PLAY
                edition.save(update_fields=["cutoff_reason", "phase"])
    elif edition.phase == Phase.PLAY and action == "swap":
        selected = nominees.filter(selected=True).order_by("title", "pk")
        unselected = nominees.filter(selected=False).order_by("title", "pk")
        form = build_form({
            "remove": forms.ModelChoiceField(
                selected,
                label="Selected game to remove",
                help_text="This game must not have recorded results.",
            ),
            "replacement": forms.ModelChoiceField(
                unselected,
                label="Game to add",
                help_text="This game must be nominated but not currently in the lineup.",
            ),
        }, data)
        if form.is_valid():
            remove = form.cleaned_data["remove"]
            replacement = form.cleaned_data["replacement"]
            if remove.scored or remove.result_set.exists():
                form.add_error("remove", "A game with recorded results cannot be replaced.")
            elif replacement.scored or replacement.result_set.exists():
                form.add_error("replacement", "A replacement game cannot already have recorded results.")
            else:
                remove.selected = False
                remove.cutoff_tied = False
                replacement.selected = True
                replacement.cutoff_tied = False
                Nomination.objects.bulk_update(
                    [remove, replacement],
                    ["selected", "cutoff_tied"],
                )
                return redirect("edition", year=year)
        return form_page(
            request, f"Swap a game in the {year} lineup", form, edition=edition,
            hint="The lineup keeps the same number of games. Replacing a game does not change any voting totals.",
            submit_label="Swap games",
        )
    elif edition.phase == Phase.PLAY and action == "archive":
        form = build_form({}, data)
        if form.is_valid():
            if not edition.historical and nominees.filter(selected=True, scored=False).exists():
                form.add_error(None, "Record results for every selected game before archiving.")
            else:
                edition.phase = Phase.ARCHIVED
                edition.save(update_fields=["phase"])
    else:
        raise Http404("That action is not available in this phase.")
    if form.is_bound and not form.errors:
        return redirect("edition", year=year)
    return form_page(request, f"{year}: {action.replace('-', ' ').capitalize()}", form,
                     edition=edition, hint=hint, **extra)


@require_safe
def ballot(request, year):
    get_edition(request, year)
    return redirect(f"{reverse('edition', kwargs={'year': year})}#ballot")


@require_http_methods(["GET", "POST"])
@transaction.atomic
def manage_game(request, year, pk, action):
    organizer(request)
    edition = get_edition(request, year)
    if action in {"scoring", "notes"}:
        game = get_object_or_404(edition.nomination_set, pk=pk)
    else:
        if edition.phase != Phase.PLAY:
            raise Http404
        game = get_object_or_404(edition.nomination_set, pk=pk, selected=True)
    data = request.POST if request.method == "POST" else None
    hint = ""
    extra = {}
    if action == "scoring":
        hint = "These rules apply only to this edition."
        if game.scored:
            hint += " Saving recalculates points and standings without changing recorded placements."
        elif edition.phase == Phase.OPEN:
            hint += " Voters will see the new rules; existing ballots are kept and can be revised until voting closes."
        extra["presets"] = SCORING_PRESETS
        form = ScoringForm(data, initial={"mode": game.mode, "awards": ", ".join(map(str, game.awards))})
        if form.is_valid():
            game.mode = form.cleaned_data["mode"]
            game.awards = form.cleaned_data["awards"]
            game.save(update_fields=["mode", "awards"])
            if game.scored:
                records = list(game.result_set.all())
                for record in records:
                    record.points = game.points_for_place(record.place)
                Result.objects.bulk_update(records, ["points"])
    elif action == "notes":
        hint = "Track game-night status or record notes specific to this year's edition."
        form = NominationTrackingForm(data, instance=game)
        if form.is_valid():
            form.save()
    elif action == "results" and game.awards:
        hint = "Leave a competitor blank if they did not play or their placement is unknown."
        extra["scoring_preview"] = {
            "mode": game.get_mode_display(),
            "awards": game.awards,
            "historical": edition.historical,
        }
        initial = {str(record.competitor_id): record.place for record in game.result_set.all()}
        form = ResultsForm(list(edition.competitor_set.all()), data, initial=initial,
                           historical=edition.historical)
        if form.is_valid():
            game.result_set.all().delete()
            Result.objects.bulk_create([
                Result(nomination=game, competitor_id=int(person), place=place,
                       points=game.points_for_place(place))
                for person, place in form.cleaned_data.items() if place is not None
            ])
            game.scored = True
            game.play_status = Nomination.PlayStatus.COMPLETED
            game.save(update_fields=["scored", "play_status"])
    elif action == "historical-votes" and edition.historical:
        hint = "Enter any known named votes in their original format. Note gaps explicitly."
        form = build_form({
            "votes": forms.CharField(widget=forms.Textarea, max_length=10000, required=False),
        }, data, {"votes": game.historical_votes})
        if form.is_valid():
            game.historical_votes = form.cleaned_data["votes"]
            game.save(update_fields=["historical_votes"])
    else:
        raise Http404
    if form.is_bound and not form.errors:
        return redirect("edition", year=year)
    return form_page(request, f"{game.title}: {action.replace('-', ' ')}", form, edition=edition, hint=hint, **extra)


@require_safe
def catalog(request):
    return render(request, "olympics/catalog.html", {
        "games": Game.objects.all(), "organizer": request.member.is_organizer,
    })


@require_safe
def game_detail(request, pk):
    game = get_object_or_404(Game, pk=pk)
    history = game.nomination_set.filter(edition__phase=Phase.ARCHIVED).select_related(
        "edition"
    ).prefetch_related("result_set__competitor").order_by("-edition__year")
    archived = []
    for entry in history:
        votes = None
        if not entry.edition.historical:
            votes = []
            for voter in entry.edition.voter_set.order_by("name", "pk"):
                ranking = voter.ranking
                if ranking is None:
                    vote = "Abstained"
                elif entry.pk in ranking:
                    index = ranking.index(entry.pk)
                    vote = f"Rank {index + 1} ({entry.edition.slots - index} points)"
                else:
                    vote = "Unranked"
                votes.append((voter.name, vote))
        archived.append((entry, votes))
    return render(request, "olympics/game.html", {
        "game": game, "history": archived, "organizer": request.member.is_organizer,
    })


@require_http_methods(["GET", "POST"])
def edit_game(request, pk=None):
    organizer(request)
    game = get_object_or_404(Game, pk=pk) if pk is not None else None
    form_class = WikidataGameForm if game is not None and game.wikidata_id else GameForm
    form = form_class(request.POST if request.method == "POST" else None, instance=game)
    if game is not None and game.bgg_id:
        for field in ("title", "year", "min_players", "max_players", "playing_time"):
            form.fields[field].disabled = True
    if form.is_valid():
        return redirect("game", pk=form.save().pk)
    return form_page(request, "Edit game" if game else "Add game manually", form)


@require_http_methods(["GET", "POST"])
def bgg_search(request):
    organizer(request)
    results = []
    error = ""
    search_form = BGGSearchForm(request.GET if request.GET else None)
    searched = False
    if request.method == "POST":
        form = build_form({"id": forms.IntegerField(min_value=1, max_value=999999999)}, request.POST)
        if not form.is_valid():
            error = "Choose a valid BoardGameGeek game to import."
        else:
            game_id = form.cleaned_data["id"]
            try:
                game = Game.objects.filter(bgg_id=game_id).first()
                if game is None:
                    game, _ = Game.objects.get_or_create(bgg_id=game_id, defaults=bgg.details(game_id))
                return redirect("game", pk=game.pk)
            except bgg.BGGError as failure:
                error = str(failure)
    elif search_form.is_bound and search_form.is_valid():
        searched = True
        try:
            results = bgg.search(search_form.cleaned_data["q"], players=search_form.cleaned_data["players"])
        except bgg.BGGError as failure:
            error = str(failure)
    return render(request, "olympics/bgg.html", {
        "results": results, "search_form": search_form, "searched": searched, "error": error,
    })
