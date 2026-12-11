import { describe, expect, it } from "vitest";
import { kindLabel, localize, publicationVersionBucketLabel, t } from "../src/core/i18n";

describe("localize", () => {
  it("on ru always returns the first argument, even when an en variant exists", () => {
    expect(localize("Иванов", "Ivanov", "ru")).toBe("Иванов");
  });

  it("on en returns the second argument when present", () => {
    expect(localize("Иванов", "Ivanov", "en")).toBe("Ivanov");
  });

  it("on en falls back to the ru variant when there is no en variant (undefined or empty string)", () => {
    expect(localize("Иванов", undefined, "en")).toBe("Иванов");
    expect(localize("Иванов", "", "en")).toBe("Иванов");
  });
});

describe("t", () => {
  it("returns different strings for ru and en for the same key", () => {
    expect(t("tab.authors", "ru")).toBe("Авторы");
    expect(t("tab.authors", "en")).toBe("Authors");
  });
});

describe("publicationVersionBucketLabel", () => {
  it("localizes the rule categories instead of exposing machine IDs", () => {
    expect(publicationVersionBucketLabel("MISSED_BY_NORM", "ru")).toBe("Совпадающие названия с разным оформлением");
    expect(publicationVersionBucketLabel("PREPRINT_PUBLISHED", "en")).toBe("Preprint and published article");
    expect(publicationVersionBucketLabel("RU_EN_TRANSLATION", "ru")).toBe("Русская и английская версии");
    expect(publicationVersionBucketLabel("DOI_SIBLING", "en")).toBe("Publication revisions with related DOIs");
    expect(publicationVersionBucketLabel("MEDIUM_FUZZY_CONF_JOURNAL", "ru")).toBe("Доклад и журнальная статья");
    expect(publicationVersionBucketLabel("MEDIUM_FUZZY_RELATED", "en")).toBe("Related publications");
    for (const bucket of [
      "MISSED_BY_NORM", "DOI_SIBLING", "PREPRINT_PUBLISHED", "RU_EN_TRANSLATION", "STRONG_FUZZY",
      "MEDIUM_FUZZY", "MEDIUM_FUZZY_STRONG", "MEDIUM_FUZZY_LLM_SAME", "MEDIUM_FUZZY_CONF_JOURNAL",
      "MEDIUM_FUZZY_RELATED", "ERRATUM", "SERIES_NOT_VERSION", "SUPPLEMENT_OR_REVIEW", "COVER",
    ]) {
      expect(publicationVersionBucketLabel(bucket, "en")).not.toBe("Other version relationship");
    }
  });

  it("handles old, unknown and prototype-like identifiers as plain labels", () => {
    expect(publicationVersionBucketLabel(undefined, "ru")).toBe("Тип версии не указан");
    expect(publicationVersionBucketLabel("", "en")).toBe("Version type not specified");
    for (const bucket of ["FUTURE_BUCKET", "constructor", "__proto__"]) {
      expect(publicationVersionBucketLabel(bucket, "ru")).toBe("Другая связь версий");
      expect(publicationVersionBucketLabel(bucket, "en")).toBe("Other version relationship");
    }
  });
});

describe("kindLabel", () => {
  it("builds the kind.<kind> key and returns the right translation", () => {
    expect(kindLabel("author", "ru")).toBe("Автор");
    expect(kindLabel("dept", "en")).toBe("Department");
  });
});
