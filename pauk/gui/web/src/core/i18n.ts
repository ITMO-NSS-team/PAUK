import type { NodeKind } from "../contracts/graph";

export type Lang = "ru" | "en";

/** Uses the other language when the preferred variant is absent or invalid. */
export function localize(ru: unknown, en: unknown, lang: Lang): string {
  const preferred = lang === "en" ? en : ru;
  const fallback = lang === "en" ? ru : en;
  if (typeof preferred === "string" && preferred.trim()) return preferred;
  return typeof fallback === "string" && fallback.trim() ? fallback : "";
}

export type LocaleKey =
  | `filter.repo.${"pub" | "person" | "coauthor" | "owner" | "semantic"}`
  | "filter.repoHint"
  | "edge.disabled"
  | "edge.unknownReason"
  | "filter.displayOptions"
  | "filter.revealed"
  | "mobile.list"
  | "mobile.details"
  | "mobile.close"
  | "details.failed"
  | "details.unavailable"
  | "details.retry"
  | "tab.authors"
  | "tab.repos"
  | "tab.pubs"
  | "tab.search"
  | `kind.${NodeKind | "dept"}`
  | "kind.edge"
  | "field.key"
  | "field.kind"
  | "field.dept"
  | "field.pubsCount"
  | "field.degree"
  | "field.nameVariantsOpenalex"
  | "field.nameVariantsOrcid"
  | "field.github"
  | "field.orcid"
  | "field.stars"
  | "field.description"
  | "field.ownerType"
  | "field.license"
  | "field.hasReadme"
  | "field.similarRepos"
  | "field.repoVia"
  | "field.grants"
  | "grant.kind"
  | "grant.funder"
  | "grant.export"
  | "grant.downloadCsv"
  | "field.implemented"
  | "field.groupWhy"
  | `group.kind.${"org" | "field"}`
  | `group.why.${"org" | "field"}`
  | `via.${"pub" | "person" | "coauthor" | "owner" | "semantic"}`
  | "field.semanticScore"
  | "field.report"
  | "field.video"
  | "action.watchVideo"
  | "field.openalexId"
  | "field.googleScholar"
  | "field.email"
  | "field.affiliations"
  | "field.pubType"
  | "field.pubFields"
  | "field.abstract"
  | "field.openalexUrl"
  | "field.sources"
  | "field.year"
  | "field.yearUnknown"
  | "field.unknownDept"
  | "field.edgeFrom"
  | "field.edgeTo"
  | "field.edgeWeight"
  | "field.publicationVersion"
  | "field.versionOf"
  | "field.hasVersions"
  | `version.bucket.${
      | "normalizedTitle"
      | "doiRevision"
      | "preprint"
      | "translation"
      | "strongSimilarity"
      | "similarity"
      | "conferenceJournal"
      | "erratum"
      | "series"
      | "supplement"
      | "cover"
      | "related"
      | "unknown"
      | "other"}`
  | "field.sharedPubs"
  | "field.sharedAuthors"
  | "field.topCoauthors"
  | "field.relatedDepts"
  | "field.contributors"
  | "field.loadingDetails"
  | "field.authorsCount"
  | "field.reposCount"
  | "field.deptsCount"
  | "field.total"
  | "overview.title"
  | "overview.avgPubsPerAuthor"
  | "overview.itmoAuthors"
  | "overview.externalAuthors"
  | "overview.knownYear"
  | "chart.authorsByDept"
  | "chart.pubsByYear"
  | "chart.reposByStars"
  | "field.doi"
  | "field.code"
  | "field.createdAt"
  | "field.updatedAt"
  | "field.corresponding"
  | "field.authorPosition"
  | "section.general"
  | "section.authorConnections"
  | "section.private"
  | "section.service"
  | "search.placeholder"
  | "search.pubsCountShort"
  | "search.trigger"
  | "list.showMore"
  | "list.showLess"
  | "search.browseDepts"
  | "tab.searchPlaceholder"
  | "tab.noResults"
  | "tab.prevPage"
  | "tab.nextPage"
  | "filter.coauth"
  | "filter.sharedAuthors"
  | "filter.yearMax"
  | "filter.showNoDept"
  | "filter.showExternal"
  | "filter.showIsolated"
  | "filter.showIsolatedHint"
  | "filter.edgeZoom"
  | "filter.nodeSize"
  | "filter.labelZoom"
  | "map.zoomIn"
  | "map.zoomOut"
  | "map.zoomReset"
  | "filter.showRegions"
  | "filter.regionZoom"
  | "filter.regionMinNodes"
  | "brand.backToMenu"
  | "section.filters"
  | "section.quickSearch"
  | "start.badge"
  | "start.title"
  | "start.subtitle"
  | "start.cta"
  | "start.loading"
  | "start.rendering"
  | "start.error"
  | "start.errorFetch"
  | "start.errorFetchHint"
  | "start.errorRender";

const LOCALES: Record<Lang, Record<LocaleKey, string>> = {
  ru: {
    "filter.repo.pub": "Общая публикация",
    "filter.repo.person": "Общий участник ИТМО",
    "filter.repo.coauthor": "Общий автор связанных работ",
    "filter.repo.owner": "Общий владелец",
    "filter.repo.semantic": "Сходство описаний",
    "filter.repoHint":
      "Ребро видно, пока включена хотя бы одна причина. Пунктир — только сходство. Точки не перемещаются.",
    "edge.disabled": "фильтр выключен",
    "edge.unknownReason": "Причина связи не указана",
    "filter.displayOptions": "Настройки отображения",
    "filter.revealed": "Фильтры изменены, чтобы показать выбранную запись.",
    "mobile.list": "Список и фильтры",
    "mobile.details": "Обзор и карточка",
    "mobile.close": "Закрыть панель",
    "details.unavailable": "Подробности недоступны.",
    "details.failed": "Не удалось загрузить подробности.",
    "details.retry": "Повторить",
    "tab.authors": "Авторы",
    "tab.repos": "Репозитории",
    "tab.pubs": "Публикации",
    "tab.search": "Поиск",
    "kind.author": "Автор",
    "kind.repo": "Репозиторий",
    "kind.pub": "Публикация",
    "kind.dept": "Департамент",
    "kind.edge": "Связь",
    "field.key": "Ключ",
    "field.kind": "Тип",
    "field.dept": "Департамент",
    "field.pubsCount": "Публикаций",
    "field.degree": "Учёная степень",
    "field.nameVariantsOpenalex": "Варианты написания (OpenAlex)",
    "field.nameVariantsOrcid": "Варианты написания (ORCID)",
    "field.github": "GitHub",
    "field.orcid": "ORCID",
    "field.stars": "Звёзд",
    "field.description": "Описание",
    "field.ownerType": "Тип владельца",
    "field.license": "Лицензия",
    "field.hasReadme": "Есть README",
    "field.similarRepos": "Возможно похожие по описанию (косинус)",
    "field.repoVia": "Связаны через",
    "field.grants": "Гранты",
    "grant.kind": "Грант",
    "grant.funder": "Фонд",
    "grant.export": "Список статей",
    "grant.downloadCsv": "Скачать CSV",
    "field.implemented": "реализовано",
    "field.groupWhy": "Почему вместе",
    "group.kind.org": "GitHub-организация",
    "group.kind.field": "Область",
    "group.why.org":
      "Департамент неизвестен, репозитории сгруппированы по организации-владельцу на GitHub.",
    "group.why.field":
      "Нет ни департамента, ни организации, сгруппированы по области публикаций, которые они реализуют.",
    "via.pub": "общую публикацию",
    "via.person": "общего участника ИТМО",
    "via.coauthor": "соавтора статей",
    "via.owner": "общего владельца",
    "via.semantic": "сходство описаний",
    "field.semanticScore": "Косинус сходства",
    "field.report": "Отчет",
    "field.video": "Видео",
    "action.watchVideo": "Смотреть видео",
    "field.openalexId": "OpenAlex",
    "field.googleScholar": "Google Scholar",
    "field.email": "Email",
    "field.affiliations": "Аффилиации",
    "field.pubType": "Тип публикации",
    "field.pubFields": "Направления",
    "field.abstract": "Аннотация",
    "field.openalexUrl": "OpenAlex",
    "field.sources": "Источники",
    "field.year": "Год",
    "field.yearUnknown": "неизвестен",
    "field.unknownDept": "—",
    "field.edgeFrom": "От",
    "field.edgeTo": "К",
    "field.edgeWeight": "Вес",
    "field.publicationVersion": "Версия публикации (IS_VERSION)",
    "field.versionOf": "Является версией",
    "field.hasVersions": "Связанные версии",
    "version.bucket.normalizedTitle": "Совпадающие названия с разным оформлением",
    "version.bucket.doiRevision": "Редакции публикации со связанными DOI",
    "version.bucket.preprint": "Препринт и опубликованная статья",
    "version.bucket.translation": "Русская и английская версии",
    "version.bucket.strongSimilarity": "Близкие названия и общие авторы",
    "version.bucket.similarity": "Сходные публикации",
    "version.bucket.conferenceJournal": "Доклад и журнальная статья",
    "version.bucket.erratum": "Исправление к публикации",
    "version.bucket.series": "Части серии публикаций",
    "version.bucket.supplement": "Дополнительные материалы или рецензия",
    "version.bucket.cover": "Обложка выпуска и статья",
    "version.bucket.related": "Сопутствующие публикации",
    "version.bucket.unknown": "Тип версии не указан",
    "version.bucket.other": "Другая связь версий",
    "field.sharedPubs": "Общие публикации",
    "field.sharedAuthors": "Общие авторы",
    "field.topCoauthors": "Топ соавторов",
    "field.relatedDepts": "Связанные департаменты",
    "field.contributors": "Участники",
    "field.loadingDetails": "Подробнее",
    "field.authorsCount": "Авторов",
    "field.reposCount": "Репозиториев",
    "field.deptsCount": "Департаментов",
    "field.total": "Всего",
    "field.doi": "DOI",
    "field.code": "Код",
    "field.createdAt": "Создан",
    "field.updatedAt": "Обновлён",
    "field.corresponding": "автор для переписки",
    "field.authorPosition": "{n}-й автор",
    "section.general": "Общее",
    "section.authorConnections": "Связи автора",
    "section.private": "Приватное",
    "section.service": "Служебное",
    "overview.title": "Обзор",
    "overview.avgPubsPerAuthor": "Публикаций на автора (среднее)",
    "overview.itmoAuthors": "Из ИТМО",
    "overview.externalAuthors": "Внешних",
    "overview.knownYear": "Известен год",
    "chart.authorsByDept": "Авторы по департаментам",
    "chart.pubsByYear": "Публикации по годам",
    "chart.reposByStars": "Репозитории по звёздам",
    "search.placeholder": "Поиск по авторам, репозиториям, публикациям, департаментам…",
    "search.pubsCountShort": "публ.",
    "search.trigger": "Поиск по всему",
    "list.showMore": "Показать еще",
    "list.showLess": "Свернуть",
    "search.browseDepts": "Департаменты",
    "tab.searchPlaceholder": "Поиск…",
    "tab.noResults": "Ничего не найдено",
    "tab.prevPage": "Предыдущая страница",
    "tab.nextPage": "Следующая страница",
    "filter.coauth": "Мин. соавторство",
    "filter.sharedAuthors": "Мин. общих авторов",
    "filter.yearMax": "До года",
    "filter.showNoDept": "Показывать без департамента",
    "filter.showExternal": "Показывать внешних авторов",
    "filter.showIsolated": "Показывать изолированных авторов",
    "filter.showIsolatedHint":
      "Не больше одной публикации, без соавторов и репозиториев. Внешние соавторы учитываются, если включен их показ.",
    "filter.edgeZoom": "Порог показа рёбер",
    "filter.nodeSize": "Размер узлов",
    "filter.labelZoom": "Порог показа подписей",
    "map.zoomIn": "Приблизить",
    "map.zoomOut": "Отдалить",
    "map.zoomReset": "Сбросить масштаб",
    "filter.showRegions": "Регионы департаментов",
    "filter.regionZoom": "Порог показа регионов",
    "filter.regionMinNodes": "Мин. узлов в регионе",
    "brand.backToMenu": "← Меню",
    "section.filters": "Фильтры",
    "section.quickSearch": "Быстрый поиск",
    "start.badge": "Открытый проект ИТМО",
    "start.title": "Карта соавторства и открытого кода ИТМО",
    "start.subtitle":
      "Публикации, авторы и департаменты ИТМО — и связанные с ними open-source репозитории на GitHub.",
    "start.cta": "Смотреть карту",
    "start.loading": "Загрузка данных…",
    "start.rendering": "Отрисовка графа…",
    "start.error": "Ошибка загрузки.",
    "start.errorFetch": "Не удалось загрузить данные графа",
    "start.errorFetchHint":
      'Проверьте, что "pauk gui build" сгенерировал файлы в data/gui/private.',
    "start.errorRender":
      "Данные графа загрузились, но при отрисовке произошла ошибка. Подробности — в консоли браузера (F12).",
  },
  en: {
    "filter.repo.pub": "Shared publication",
    "filter.repo.person": "Shared ITMO contributor",
    "filter.repo.coauthor": "Shared author of related papers",
    "filter.repo.owner": "Shared owner",
    "filter.repo.semantic": "Similar descriptions",
    "filter.repoHint":
      "An edge stays visible while any reason is enabled. Dashed: similarity only. Points stay in place.",
    "edge.disabled": "filter off",
    "edge.unknownReason": "Connection reason unavailable",
    "filter.displayOptions": "Display settings",
    "filter.revealed": "Filters changed to show the selected record.",
    "mobile.list": "List and filters",
    "mobile.details": "Overview and details",
    "mobile.close": "Close panel",
    "details.unavailable": "Details unavailable.",
    "details.failed": "Could not load details.",
    "details.retry": "Retry",
    "tab.authors": "Authors",
    "tab.repos": "Repositories",
    "tab.pubs": "Publications",
    "tab.search": "Search",
    "kind.author": "Author",
    "kind.repo": "Repository",
    "kind.pub": "Publication",
    "kind.dept": "Department",
    "kind.edge": "Link",
    "field.key": "Key",
    "field.kind": "Type",
    "field.dept": "Department",
    "field.pubsCount": "Publications",
    "field.degree": "Degree",
    "field.nameVariantsOpenalex": "Other spellings (OpenAlex)",
    "field.nameVariantsOrcid": "Other spellings (ORCID)",
    "field.github": "GitHub",
    "field.orcid": "ORCID",
    "field.stars": "Stars",
    "field.description": "Description",
    "field.ownerType": "Owner type",
    "field.license": "License",
    "field.hasReadme": "Has README",
    "field.similarRepos": "Possibly similar by description (cosine)",
    "field.repoVia": "Linked by",
    "field.grants": "Grants",
    "grant.kind": "Grant",
    "grant.funder": "Funder",
    "grant.export": "Publication list",
    "grant.downloadCsv": "Download CSV",
    "field.implemented": "implemented",
    "field.groupWhy": "Why together",
    "group.kind.org": "GitHub organization",
    "group.kind.field": "Field",
    "group.why.org": "No department is known, grouped by the GitHub organization that owns them.",
    "group.why.field":
      "Neither a department nor an organization, grouped by the field of the publications they implement.",
    "via.pub": "a shared publication",
    "via.person": "a shared ITMO member",
    "via.coauthor": "a co-author of their papers",
    "via.owner": "a shared owner",
    "via.semantic": "similar descriptions",
    "field.semanticScore": "Cosine similarity",
    "field.report": "Report",
    "field.video": "Video",
    "action.watchVideo": "Watch video",
    "field.openalexId": "OpenAlex",
    "field.googleScholar": "Google Scholar",
    "field.email": "Email",
    "field.affiliations": "Affiliations",
    "field.pubType": "Publication type",
    "field.pubFields": "Fields",
    "field.abstract": "Abstract",
    "field.openalexUrl": "OpenAlex",
    "field.sources": "Sources",
    "field.year": "Year",
    "field.yearUnknown": "unknown",
    "field.unknownDept": "—",
    "field.edgeFrom": "From",
    "field.edgeTo": "To",
    "field.edgeWeight": "Weight",
    "field.publicationVersion": "Publication version (IS_VERSION)",
    "field.versionOf": "Version of",
    "field.hasVersions": "Related versions",
    "version.bucket.normalizedTitle": "Matching titles with different formatting",
    "version.bucket.doiRevision": "Publication revisions with related DOIs",
    "version.bucket.preprint": "Preprint and published article",
    "version.bucket.translation": "Russian and English versions",
    "version.bucket.strongSimilarity": "Similar titles and shared authors",
    "version.bucket.similarity": "Similar publications",
    "version.bucket.conferenceJournal": "Conference paper and journal article",
    "version.bucket.erratum": "Correction to a publication",
    "version.bucket.series": "Parts of a publication series",
    "version.bucket.supplement": "Supplementary material or review",
    "version.bucket.cover": "Issue cover and article",
    "version.bucket.related": "Related publications",
    "version.bucket.unknown": "Version type not specified",
    "version.bucket.other": "Other version relationship",
    "field.sharedPubs": "Shared publications",
    "field.sharedAuthors": "Shared authors",
    "field.topCoauthors": "Top co-authors",
    "field.relatedDepts": "Related departments",
    "field.contributors": "Contributors",
    "field.loadingDetails": "More info",
    "field.authorsCount": "Authors",
    "field.reposCount": "Repositories",
    "field.deptsCount": "Departments",
    "field.total": "Total",
    "field.doi": "DOI",
    "field.code": "Code",
    "field.createdAt": "Created",
    "field.updatedAt": "Updated",
    "field.corresponding": "corresponding",
    "field.authorPosition": "author #{n}",
    "section.general": "General",
    "section.authorConnections": "Author connections",
    "section.private": "Private",
    "section.service": "Service",
    "overview.title": "Overview",
    "overview.avgPubsPerAuthor": "Publications per author (avg.)",
    "overview.itmoAuthors": "From ITMO",
    "overview.externalAuthors": "External",
    "overview.knownYear": "Known year",
    "chart.authorsByDept": "Authors by department",
    "chart.pubsByYear": "Publications by year",
    "chart.reposByStars": "Repositories by stars",
    "search.placeholder": "Search authors, repositories, publications, departments…",
    "search.pubsCountShort": "pubs",
    "search.trigger": "Search everything",
    "list.showMore": "Show more",
    "list.showLess": "Show less",
    "search.browseDepts": "Departments",
    "tab.searchPlaceholder": "Search…",
    "tab.noResults": "No results found",
    "tab.prevPage": "Previous page",
    "tab.nextPage": "Next page",
    "filter.coauth": "Min. co-authorship",
    "filter.sharedAuthors": "Min. shared authors",
    "filter.yearMax": "Up to year",
    "filter.showNoDept": "Show without department",
    "filter.showExternal": "Show external authors",
    "filter.showIsolated": "Show isolated authors",
    "filter.showIsolatedHint":
      "At most one publication, no co-authors or repositories. External co-authors count when shown.",
    "filter.edgeZoom": "Edge visibility threshold",
    "filter.nodeSize": "Node size",
    "filter.labelZoom": "Label visibility threshold",
    "map.zoomIn": "Zoom in",
    "map.zoomOut": "Zoom out",
    "map.zoomReset": "Reset zoom",
    "filter.showRegions": "Department regions",
    "filter.regionZoom": "Region visibility threshold",
    "filter.regionMinNodes": "Min. nodes per region",
    "brand.backToMenu": "← Menu",
    "section.filters": "Filters",
    "section.quickSearch": "Quick Search",
    "start.badge": "Open ITMO project",
    "start.title": "ITMO co-authorship and open-source code map",
    "start.subtitle":
      "Publications, authors and departments of ITMO — and the open-source repositories linked to them on GitHub.",
    "start.cta": "View the map",
    "start.loading": "Loading data…",
    "start.rendering": "Rendering the graph…",
    "start.error": "Loading error.",
    "start.errorFetch": "Failed to load the graph data",
    "start.errorFetchHint":
      'Make sure "pauk gui build" has generated the files in data/gui/private.',
    "start.errorRender":
      "The graph data loaded, but something failed while rendering it. See the browser console (F12) for details.",
  },
};

export function t(key: LocaleKey, lang: Lang): string {
  return LOCALES[lang][key];
}

const VERSION_BUCKET_KEYS = new Map<string, LocaleKey>([
  ["MISSED_BY_NORM", "version.bucket.normalizedTitle"],
  ["DOI_SIBLING", "version.bucket.doiRevision"],
  ["PREPRINT_PUBLISHED", "version.bucket.preprint"],
  ["RU_EN_TRANSLATION", "version.bucket.translation"],
  ["STRONG_FUZZY", "version.bucket.strongSimilarity"],
  ["MEDIUM_FUZZY", "version.bucket.similarity"],
  ["MEDIUM_FUZZY_STRONG", "version.bucket.strongSimilarity"],
  ["MEDIUM_FUZZY_LLM_SAME", "version.bucket.similarity"],
  ["MEDIUM_FUZZY_CONF_JOURNAL", "version.bucket.conferenceJournal"],
  ["ERRATUM", "version.bucket.erratum"],
  ["SERIES_NOT_VERSION", "version.bucket.series"],
  ["SUPPLEMENT_OR_REVIEW", "version.bucket.supplement"],
  ["COVER", "version.bucket.cover"],
  ["MEDIUM_FUZZY_RELATED", "version.bucket.related"],
]);

/** Machine bucket IDs stay out of reader-facing cards, including unknown future buckets. */
export function publicationVersionBucketLabel(bucket: string | undefined, lang: Lang): string {
  return t(VERSION_BUCKET_KEYS.get(bucket ?? "") ?? (bucket ? "version.bucket.other" : "version.bucket.unknown"), lang);
}

export function kindLabel(kind: NodeKind | "dept", lang: Lang): string {
  return t(`kind.${kind}`, lang);
}
