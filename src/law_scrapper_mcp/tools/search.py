"""Search legal acts tool."""

import logging
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import Field

from law_scrapper_mcp.config import settings
from law_scrapper_mcp.context import AppContext, get_app_context
from law_scrapper_mcp.models.enums import DetailLevel
from law_scrapper_mcp.models.tool_outputs import EnrichedResponse, SearchOutput
from law_scrapper_mcp.services.pagination import parse_non_negative
from law_scrapper_mcp.services.response_enrichment import search_hints
from law_scrapper_mcp.tools.annotations import READ_ONLY_REMOTE
from law_scrapper_mcp.tools.error_handling import handle_tool_errors

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_LIMIT = 20


def register(mcp: MCPServer[AppContext]) -> None:
    """Register search tool."""

    @mcp.tool(
        title="Wyszukiwanie aktów prawnych",
        annotations=READ_ONLY_REMOTE,
        meta={"tags": ["search"]},
    )
    @handle_tool_errors
    async def search_legal_acts(
        ctx: Context[AppContext],
        publisher: Annotated[
            str,
            Field(
                description=(
                    "Kod wydawcy: 'DU' (Dziennik Ustaw) lub 'MP' (Monitor Polski). Domyślnie 'DU'. "
                    "Aktywne moduły źródeł dodają własne kody i nazwy (np. dzienniki wojewódzkie: POL_WOJ_PM lub "
                    "'pomorskie'); pełna lista: get_system_metadata(category='publishers')."
                )
            ),
        ] = "DU",
        year: Annotated[
            str | int | None,
            Field(description="Rok publikacji (np. 2024)."),
        ] = None,
        keywords: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Słowa kluczowe z systemu Sejmu (logika AND — wiele słów zawęża wyniki). "
                    "Aby uzyskać logikę OR, wykonaj oddzielne wyszukiwanie dla każdego słowa. "
                    "Użyj get_system_metadata(category='keywords') aby poznać dostępne słowa kluczowe."
                ),
            ),
        ] = None,
        date_from: Annotated[
            str | None,
            Field(description="Data wejścia w życie OD (YYYY-MM-DD). Filtruje akty które weszły w życie od tej daty."),
        ] = None,
        date_to: Annotated[
            str | None,
            Field(description="Data wejścia w życie DO (YYYY-MM-DD). Filtruje akty które weszły w życie do tej daty."),
        ] = None,
        title: Annotated[
            str | None,
            Field(
                description=(
                    "Szukaj w tytule aktu (dopasowanie podciągu). Np. 'budżet', 'przeciwpożarow', 'podatek dochodowy'."
                ),
            ),
        ] = None,
        act_type: Annotated[
            str | None,
            Field(
                description=(
                    "Typ dokumentu (dokładne dopasowanie). Dostępne wartości: "
                    "'Ustawa', 'Rozporządzenie', 'Obwieszczenie', 'Komunikat', "
                    "'Uchwała', 'Zarządzenie', 'Wyrok', 'Postanowienie', 'Oświadczenie rządowe'. "
                    "Użyj get_system_metadata(category='types') aby zobaczyć pełną listę."
                ),
            ),
        ] = None,
        pub_date_from: Annotated[
            str | None,
            Field(description="Data publikacji/ogłoszenia OD (YYYY-MM-DD). Filtruje po dacie ogłoszenia w dzienniku."),
        ] = None,
        pub_date_to: Annotated[
            str | None,
            Field(description="Data publikacji/ogłoszenia DO (YYYY-MM-DD). Filtruje po dacie ogłoszenia w dzienniku."),
        ] = None,
        in_force: Annotated[
            str | bool | None,
            Field(
                description=(
                    "Filtruj po obowiązywaniu: true = tylko akty obecnie obowiązujące, "
                    "false = tylko akty nieobowiązujące, None = wszystkie."
                ),
            ),
        ] = None,
        limit: Annotated[
            str | int | None,
            Field(
                description=(
                    "Maksymalna liczba wyników do zwrócenia. Domyślnie 20. "
                    "Przydatne do ograniczenia dużych zbiorów. Nie jest przycinana do 100 jak w "
                    "pozostałych narzędziach listujących, ponieważ trafia wprost do zapytania do "
                    "api.sejm.gov.pl — publicznej usługi instytucji państwowej. "
                    "Podawaj najmniejszą wystarczającą wartość."
                ),
            ),
        ] = None,
        offset: Annotated[
            str | int | None,
            Field(description="Liczba wyników do pominięcia (paginacja). Użyj z parametrem limit."),
        ] = None,
        detail_level: Annotated[
            str,
            Field(
                description=(
                    "Poziom szczegółowości wyników: 'minimal' (ELI, tytuł, status), "
                    "'standard' (+ typ, daty, obowiązywanie), 'full' (wszystkie pola). Domyślnie 'standard'."
                ),
            ),
        ] = "standard",
    ) -> EnrichedResponse[SearchOutput]:
        """
        Wyszukaj polskie akty prawne z Dziennika Ustaw (DU), Monitora Polskiego (MP)
        oraz aktywnych modułów źródeł (np. dzienników wojewódzkich).

        UWAGA: Wszystkie słowa kluczowe muszą wystąpić jednocześnie (logika AND).
        Szukaj jednego słowa na raz dla logiki OR.

        Kiedy użyć: Gdy znasz słowa kluczowe, tytuł, typ lub kryteria wyszukiwania.
        Kiedy NIE używać: Gdy chcesz przeglądać cały rocznik → użyj browse_acts.

        Po wyszukiwaniu możesz użyć filter_results(result_set_id=...) aby dalej zawęzić wyniki
        (np. regex na tytułach, filtr po typie dokumentu).

        Przykłady:
        - search_legal_acts(keywords=["podatek"], year=2024) - Akty podatkowe z 2024
        - search_legal_acts(act_type="Ustawa", title="zdrowotny") - Ustawy o zdrowiu
        - search_legal_acts(act_type="Rozporządzenie", year=2024, in_force=True) - Obowiązujące rozporządzenia z 2024
        - search_legal_acts(publisher="MP", year=2024, limit=10) - 10 aktów z MP z 2024
        - search_legal_acts(date_from="2024-01-01", date_to="2024-06-30") - Akty wchodzące w życie I poł. 2024
        - search_legal_acts(pub_date_from="2024-03-01", pub_date_to="2024-03-31") - Ogłoszone w marcu 2024
        - search_legal_acts(title="budżet", year=2024) - Akty budżetowe z 2024
        """
        search_service = get_app_context(ctx).search_service

        # Loud, like every other list tool (#18). Suppressing the parse turned
        # `offset="abc"` into page one and `limit="x"` into twenty with no signal that
        # the call had been misread — and `year="abc"` into a search across the whole
        # publisher, which is the same defect on the parameter that costs the most.
        # `limit` keeps no upper clamp (P5, pinned by
        # `test_limit_above_the_shared_maximum_is_not_clamped`) but does need a floor:
        # the upstream request is the whole cost of this tool, and an empty page still
        # pays for one record.
        year_int: int | None = None
        if year is not None:
            try:
                year_int = int(year)
            except (ValueError, TypeError) as e:
                raise ValueError("Parametr 'year' musi być liczbą całkowitą.") from e

        limit_int: int | None = None
        if limit is not None:
            try:
                limit_int = int(limit)
            except (ValueError, TypeError) as e:
                raise ValueError("Parametr 'limit' musi być liczbą całkowitą.") from e
            if limit_int < 1:
                raise ValueError("Parametr 'limit' musi być większy od zera.")

        offset_int: int | None = None
        if offset is not None:
            offset_int = parse_non_negative(offset, name="offset", default=0)

        in_force_bool: bool | None = None
        if in_force is not None:
            in_force_bool = in_force.lower() in ("true", "1", "yes") if isinstance(in_force, str) else bool(in_force)

        try:
            detail_enum = DetailLevel(detail_level)
        except ValueError:
            detail_enum = DetailLevel.STANDARD

        output = await search_service.search(
            publisher=publisher,
            year=year_int,
            keywords=keywords,
            date_from=date_from,
            date_to=date_to,
            title=title,
            act_type=act_type,
            pub_date_from=pub_date_from,
            pub_date_to=pub_date_to,
            in_force=in_force_bool,
            limit=limit_int,
            offset=offset_int,
            detail_level=detail_enum,
        )

        effective_limit = limit_int if limit_int is not None else DEFAULT_SEARCH_LIMIT
        first_eli = output.results[0].eli if output.results else None

        # Only this tool knows which parameters it accepts, so it builds the next call
        # itself (D8). Values are the parsed ones, not the raw string inputs, so the hint
        # round-trips: what the model copies back is what this call actually used.
        next_call_params: dict[str, Any] = {"publisher": publisher}
        if year_int is not None:
            next_call_params["year"] = year_int
        if keywords:
            next_call_params["keywords"] = keywords
        if date_from:
            next_call_params["date_from"] = date_from
        if date_to:
            next_call_params["date_to"] = date_to
        if title:
            next_call_params["title"] = title
        if act_type:
            next_call_params["act_type"] = act_type
        if pub_date_from:
            next_call_params["pub_date_from"] = pub_date_from
        if pub_date_to:
            next_call_params["pub_date_to"] = pub_date_to
        if in_force_bool is not None:
            next_call_params["in_force"] = in_force_bool
        if detail_enum is not DetailLevel.STANDARD:
            next_call_params["detail_level"] = detail_enum.value

        return EnrichedResponse[SearchOutput](
            data=output,
            hints=search_hints(
                output.total_count,
                output.returned_count > 0,
                first_eli,
                output.result_set_id,
                tool_name="search_legal_acts",
                next_call_params=next_call_params,
                filter_max_records=settings.effective_filter_max_records,
                scope=output.result_set_scope,
                offset=offset_int or 0,
                returned_count=output.returned_count,
                applied_limit=effective_limit,
                coverage_gap=output.coverage_gap,
            ),
        )
