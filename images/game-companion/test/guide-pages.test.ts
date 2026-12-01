import { describe, expect, it, vi } from "vitest";
import {
  checkboxProgress,
  findInPages,
  GuidePageService,
  missableMarks,
  type PageText,
  whereInPages,
} from "../src/server/guide-pages.js";

// Code-unit mode (no `u` flag): matches a half of a surrogate pair standing alone.
const LONE_SURROGATE = /[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/;

const page = (id: string, text: string, title = `Page ${id}`): PageText => ({
  id,
  title,
  url: `/doc/${id}`,
  text,
});

describe("findInPages", () => {
  it("matches case-insensitively and reports the page", () => {
    const r = findInPages([page("a", "Collect the Sample Quest item")], "SAMPLE quest");
    expect(r).toEqual({
      matches: [
        {
          pageTitle: "Page a",
          pageUrl: "/doc/a",
          heading: null,
          snippet: "Collect the Sample Quest item",
        },
      ],
      truncated: false,
    });
  });

  it("gives one match per line, even when the line repeats the text", () => {
    const r = findInPages([page("a", "foo foo foo\nbar\nfoo")], "foo");
    expect(r.matches.map((m) => m.snippet)).toEqual(["foo foo foo", "foo"]);
  });

  it("searches pages in the given order and lines top to bottom", () => {
    const r = findInPages([page("b", "x one\nx two"), page("a", "x three")], "x");
    expect(r.matches.map((m) => m.snippet)).toEqual(["x one", "x two", "x three"]);
    expect(r.matches.map((m) => m.pageUrl)).toEqual(["/doc/b", "/doc/b", "/doc/a"]);
  });

  it("treats CRLF as a line break", () => {
    const r = findInPages([page("a", "# Head\r\nfind me\r\nother")], "find me");
    expect(r.matches).toHaveLength(1);
    expect(r.matches[0]?.snippet).toBe("find me");
    expect(r.matches[0]?.heading).toBe("Head");
  });

  describe("heading", () => {
    it("is null before any heading", () => {
      expect(findInPages([page("a", "intro needle")], "needle").matches[0]?.heading).toBeNull();
    });

    it("is the nearest heading above, markers removed", () => {
      const text = "# Top\nneedle one\n### Deep  heading ##\nneedle two\n## Next\n- needle three";
      const r = findInPages([page("a", text)], "needle");
      expect(r.matches.map((m) => m.heading)).toEqual(["Top", "Deep  heading", "Next"]);
    });

    it("does not leak from an earlier page", () => {
      const r = findInPages([page("a", "# Section A\nbody"), page("b", "needle")], "needle");
      expect(r.matches[0]?.heading).toBeNull();
    });

    it("keeps a trailing # that belongs to the text", () => {
      const r = findInPages([page("a", "## Learning C#\nneedle")], "needle");
      expect(r.matches[0]?.heading).toBe("Learning C#");
    });

    it("needs a space after the markers and at most six of them", () => {
      const text = "#nospace\n####### seven\nneedle";
      expect(findInPages([page("a", text)], "needle").matches[0]?.heading).toBeNull();
    });

    it("lets a heading line match, with the heading above it", () => {
      const r = findInPages([page("a", "# One\n## Needle Two")], "needle");
      expect(r.matches).toHaveLength(1);
      expect(r.matches[0]).toMatchObject({ heading: "One", snippet: "## Needle Two" });
    });
  });

  describe("snippet", () => {
    const snip = (line: string, q = "x"): string | undefined =>
      findInPages([page("a", line)], q).matches[0]?.snippet;

    it.each([
      ["- [ ] x task", "x task"],
      ["- [x] x done", "x done"],
      ["  - [X] x nested", "x nested"],
      ["* x bullet", "x bullet"],
      ["> x quote", "x quote"],
      ["1. x numbered", "x numbered"],
      ["12. x numbered", "x numbered"],
      ["> - [ ] x quoted task", "x quoted task"],
    ])("removes the leading marker of %j", (line, expected) => {
      expect(snip(line)).toBe(expected);
    });

    it("removes bold, underscore-bold and code markers", () => {
      expect(snip("**x** and __x__ and `x`")).toBe("x and x and x");
    });

    it("turns a markdown link into its text", () => {
      expect(snip("see [x page](https://example.test/a_(b)) now")).toBe("see x page now");
      expect(snip("[x](/doc/abc) and [y](/doc/def)")).toBe("x and y");
    });

    it("collapses whitespace", () => {
      expect(snip("x   a \t b")).toBe("x a b");
    });

    it("keeps a heading line's markers (it is a line like any other)", () => {
      expect(snip("## x head")).toBe("## x head");
    });

    it("cuts at 160 characters with an ellipsis", () => {
      const long = `x${"a".repeat(300)}`;
      const s = snip(long) as string;
      expect(s).toHaveLength(160);
      expect(s.endsWith("…")).toBe(true);
      expect(s.slice(0, 159)).toBe(long.slice(0, 159));
    });

    it("leaves a line of exactly 160 characters whole", () => {
      const exact = `x${"a".repeat(159)}`;
      expect(snip(exact)).toBe(exact);
    });

    it("shows a match near the end of a long line, cutting only the start", () => {
      const line = `${"a".repeat(380)} Needle ${"b".repeat(10)}`;
      const s = snip(line, "needle") as string;
      expect(s.length).toBeLessThanOrEqual(160);
      expect(s).toContain("Needle");
      expect(s.startsWith("…")).toBe(true);
      expect(s.endsWith("…")).toBe(false);
      expect(s.endsWith("b".repeat(10))).toBe(true);
    });

    it("centres a match in the middle of a long line, cutting both ends", () => {
      const line = `${"a".repeat(200)}Needle${"b".repeat(200)}`;
      const s = snip(line, "needle") as string;
      expect(s).toHaveLength(160);
      expect(s.startsWith("…a")).toBe(true);
      expect(s.endsWith("b…")).toBe(true);
      const at = s.indexOf("Needle");
      expect(at).toBeGreaterThan(60);
      expect(at + 6).toBeLessThan(100);
    });

    it("starts at the line's start when the match is near it", () => {
      const line = `Needle ${"b".repeat(300)}`;
      const s = snip(line, "needle") as string;
      expect(s).toHaveLength(160);
      expect(s.startsWith("Needle b")).toBe(true);
      expect(s.endsWith("…")).toBe(true);
    });

    it("falls back to the start when the cleaned line no longer holds the text", () => {
      const line = `${"a".repeat(300)} [x](/doc/needle)`;
      const s = snip(line, "/doc/needle") as string;
      expect(s).toHaveLength(160);
      expect(s.startsWith("aaa")).toBe(true);
    });

    it("never splits a surrogate pair at the end of the cut", () => {
      const line = `x${"a".repeat(157)}\u{1F600}${"b".repeat(200)}`;
      const s = snip(line) as string;
      expect(LONE_SURROGATE.test(s)).toBe(false);
      expect(s.endsWith("…")).toBe(true);
      expect(s.length).toBeLessThanOrEqual(160);
    });

    it("never splits a surrogate pair at the start of the window", () => {
      // The window start lands between the two halves of the emoji.
      const line = `${"a".repeat(250)}\u{1F600}${"b".repeat(151)} needle`;
      const s = snip(line, "needle") as string;
      expect(LONE_SURROGATE.test(s)).toBe(false);
      expect(s.startsWith("…")).toBe(true);
      expect(s).toContain("needle");
      expect(s.length).toBeLessThanOrEqual(160);
    });

    it("matches case-insensitively where lower-casing changes the length", () => {
      expect(snip("\u0130stanbul Target", "target")).toBe("\u0130stanbul Target");
      expect(snip("Target \u0130\u0130\u0130", "\u0130\u0130")).toBe("Target \u0130\u0130\u0130");
    });

    it("keeps the match in view when earlier characters change length when lower-cased", () => {
      const line = `${"\u0130".repeat(150)}${"x".repeat(150)} TARGET ${"y".repeat(200)}`;
      const s = snip(line, "target") as string;
      expect(s).toContain("TARGET");
      expect(s.length).toBeLessThanOrEqual(160);
    });

    it("stays fast on a long run of unclosed brackets", () => {
      const evil = `x${"[a](".repeat(20000)}`;
      const t = Date.now();
      expect(snip(evil)).toHaveLength(160);
      expect(Date.now() - t).toBeLessThan(1000);
    });
  });

  describe("heading text is plain text", () => {
    const headingOf = (line: string): string | null | undefined =>
      findInPages([page("a", `${line}\nneedle`)], "needle").matches[0]?.heading;

    it("drops link syntax and emphasis marks", () => {
      expect(headingOf("## **Area One** \u2014 [map](/doc/x)")).toBe("Area One \u2014 map");
    });

    it("removes emphasis, strike and code marks and keeps escaped characters literal", () => {
      expect(headingOf("### \\*literal\\* _x_ `code`")).toBe("*literal* x code");
      expect(headingOf("## ~~old~~ *new* __bold__")).toBe("old new bold");
      expect(headingOf("## ***both*** and _**mixed**_")).toBe("both and mixed");
    });

    it("drops images and keeps link text, even with marks inside it", () => {
      expect(headingOf("## Map ![icon](/img/a.png) [**Zone** Two](/doc/z)")).toBe("Map  Zone Two");
    });

    it("keeps characters that only look like marks inside a word", () => {
      expect(headingOf("## snake_case_name and 2*3")).toBe("snake_case_name and 2*3");
    });

    it("keeps a link whose address has one level of parentheses", () => {
      expect(headingOf("## [Page](/wiki/A_(b)) end")).toBe("Page end");
    });

    it("still ends with a closing hash run removed and the cap applied after the markup", () => {
      expect(headingOf("## **Bold** title ##")).toBe("Bold title");
      const long = `## ${"[x](/u) ".repeat(100)}`;
      const h = headingOf(long) as string;
      expect(h.length).toBeLessThanOrEqual(160);
      expect(h.startsWith("x x x")).toBe(true);
    });

    it("is null when nothing but markup is left", () => {
      expect(headingOf("## ![only](/img/a.png)")).toBeNull();
    });

    it("handles a 5000-character heading of brackets promptly, within the cap", () => {
      for (const unit of ["[", "](", "[a](", "*", "_", "\\", "`"]) {
        const started = performance.now();
        const h = headingOf(`## ${unit.repeat(5000)}`);
        expect(performance.now() - started).toBeLessThan(50);
        expect((h ?? "").length).toBeLessThanOrEqual(160);
      }
    });
  });

  it("cuts a very long heading to 160 characters", () => {
    const r = findInPages([page("a", `## ${"h".repeat(300)}\nneedle`)], "needle");
    const h = r.matches[0]?.heading as string;
    expect(h).toHaveLength(160);
    expect(h.endsWith("…")).toBe(true);
    const short = findInPages([page("a", `## ${"h".repeat(160)}\nneedle`)], "needle");
    expect(short.matches[0]?.heading).toBe("h".repeat(160));
  });

  it("stops at the limit and says there was more", () => {
    const text = Array.from({ length: 5 }, (_, i) => `hit ${i}`).join("\n");
    const r = findInPages([page("a", text)], "hit", 3);
    expect(r.matches.map((m) => m.snippet)).toEqual(["hit 0", "hit 1", "hit 2"]);
    expect(r.truncated).toBe(true);
  });

  it("is not truncated when the matches exactly fill the limit", () => {
    const r = findInPages([page("a", "hit 0\nhit 1")], "hit", 2);
    expect(r.matches).toHaveLength(2);
    expect(r.truncated).toBe(false);
  });

  it("returns at most twenty matches by default", () => {
    const text = Array.from({ length: 25 }, (_, i) => `hit ${i}`).join("\n");
    const r = findInPages([page("a", text)], "hit");
    expect(r.matches).toHaveLength(20);
    expect(r.truncated).toBe(true);
  });

  it("returns nothing for an empty or whitespace-only query", () => {
    const pages = [page("a", "anything at all\n  \n")];
    expect(findInPages(pages, "")).toEqual({ matches: [], truncated: false });
    expect(findInPages(pages, "   \t ")).toEqual({ matches: [], truncated: false });
  });

  it("trims the query", () => {
    expect(findInPages([page("a", "alpha beta")], "  alpha beta  ").matches).toHaveLength(1);
  });

  it("treats regular-expression characters literally", () => {
    const pages = [page("a", "a.*( b\nplain text\n[x]")];
    expect(findInPages(pages, ".*(").matches.map((m) => m.snippet)).toEqual(["a.*( b"]);
    expect(findInPages(pages, "[x").matches).toHaveLength(1);
    expect(findInPages(pages, ".*").matches).toHaveLength(1);
  });
});

describe("whereInPages", () => {
  const where = (status: string, ...texts: string[]) =>
    whereInPages(
      texts.map((t, i) => page(`p${i}`, t)),
      status,
    ).matches;

  it("offers the heading holding a place named in the status, with the part that matched", () => {
    expect(
      whereInPages(
        [page("a", "# Sample Abbey, Mock Village & Ruined Keep\nbody", "Sample Guide")],
        "Exploring in Mock Village at Level 3",
      ),
    ).toEqual({
      matches: [
        {
          pageTitle: "Sample Guide",
          pageUrl: "/doc/a",
          heading: "Sample Abbey, Mock Village & Ruined Keep",
          phrase: "Mock Village",
        },
      ],
    });
  });

  it("matches whole words only", () => {
    expect(where("in Mock Vile now", "## Mock Village")).toEqual([]);
    expect(where("at the Portal", "## Port")).toEqual([]);
    expect(where("at the Port", "## Port")).toHaveLength(1);
  });

  it("ignores case and punctuation on both sides", () => {
    expect(where("IN MOCK-VILLAGE!!", "## mock village")).toHaveLength(1);
    expect(where("in mock village", "## Mock-Village")).toHaveLength(1);
  });

  it("matches a numbered heading and reports the phrase without the number", () => {
    const m = where("Up the road to Mock Village", "## 3. Mock Village");
    expect(m.map((x) => [x.heading, x.phrase])).toEqual([["3. Mock Village", "Mock Village"]]);
  });

  it("prefers the numbered form when the status has the number too", () => {
    const m = where("now at 3 mock village", "## 3. Mock Village");
    expect(m.map((x) => x.phrase)).toEqual(["3. Mock Village"]);
  });

  it("splits a heading at every separator", () => {
    const headings = [
      "Alpha Hall/Beta Hall | Gamma Hall: Delta Hall; Epsilon Hall (Zeta Hall) [Eta Hall]",
      "Theta Hall — Iota Hall – Kappa Hall • Lambda Hall · Mu Hall → Nu Hall",
      "Xi Hall - Omicron Hall and Pi Hall to Rho Hall or Sigma Hall",
      "Tau Hall & Quillon Hall, Phi Hall",
    ];
    const text = headings.map((h) => `## ${h}`).join("\n");
    const names =
      "Alpha Beta Gamma Delta Epsilon Zeta Eta Theta Iota Kappa Lambda Mu Nu Xi Omicron Pi Rho Sigma Tau Quillon Phi".split(
        " ",
      );
    for (const name of names) {
      const phrase = `${name} Hall`;
      expect(where(`standing in ${phrase}`, text).map((m) => m.phrase)).toEqual([phrase]);
    }
  });

  it("does not split a hyphen without spaces", () => {
    expect(where("in North-West Keep", "## North-West Keep").map((m) => m.phrase)).toEqual([
      "North-West Keep",
    ]);
  });

  it("never offers a generic heading, even when the status holds the word", () => {
    const text = "# Notes\n# Tips\n# Level\n# The Hero\n# Main Story\n# Side Quests\n# Post-Game";
    expect(where("notes tips level the hero main story side quests post game", text)).toEqual([]);
  });

  it("never offers a part of three characters or fewer, or one with no letter", () => {
    expect(where("in Ash and 2024 and 123 4567", "## Ash, 2024, 123 4567")).toEqual([]);
  });

  it("lists a longer phrase first, then document order across pages", () => {
    const m = whereInPages(
      [
        page("a", "# Mock Village\n# Sample Town"),
        page("b", "# Ruined Keep Gate\n# Mock Village Square"),
      ],
      "mock village square, ruined keep gate, sample town, mock village",
    ).matches;
    expect(m.map((x) => x.heading)).toEqual([
      "Mock Village Square",
      "Ruined Keep Gate",
      "Mock Village",
      "Sample Town",
    ]);
    const ties = whereInPages(
      [page("a", "# Alpha Hall\n# Gamma Hall"), page("b", "# Beta Hall")],
      "alpha hall beta hall gamma hall",
    ).matches;
    expect(ties.map((x) => x.heading)).toEqual(["Alpha Hall", "Gamma Hall", "Beta Hall"]);
  });

  it("returns at most five by default and honours a limit", () => {
    const names = ["Alpha", "Bravo", "Cedar", "Delta", "Ember", "Fjord", "Grove", "Haven"];
    const text = names.map((n) => `# ${n} Hall`).join("\n");
    const status = names.map((n) => `${n} Hall`).join(" ");
    expect(where(status, text).map((m) => m.phrase)).toEqual(
      names.slice(0, 5).map((n) => `${n} Hall`),
    );
    expect(whereInPages([page("a", text)], status, 2).matches).toHaveLength(2);
  });

  it("lists one heading once, however many of its parts match", () => {
    expect(where("mock village and ruined keep", "## Mock Village / Ruined Keep")).toHaveLength(1);
    expect(where("mock village and ruined keep", "## Mock Village / Ruined Keep")[0]?.phrase).toBe(
      "Mock Village",
    );
  });

  it("gives the longest matching part of a heading", () => {
    const m = where("big mock village east", "## Mock Village, Big Mock Village East");
    expect(m.map((x) => x.phrase)).toEqual(["Big Mock Village East"]);
  });

  it("gives nothing for an empty or white-space status", () => {
    expect(where("", "## Mock Village")).toEqual([]);
    expect(where("  \t ", "## Mock Village")).toEqual([]);
  });

  it("uses the plain heading text, markdown marks removed", () => {
    const m = where("in mock village", "## **Mock Village** ([map](https://example.test/m))");
    expect(m.map((x) => [x.heading, x.phrase])).toEqual([["Mock Village (map)", "Mock Village"]]);
  });

  it("answers within three seconds for 20 pages of 5000 lines, 2000 headings and a long status", () => {
    const pages = Array.from({ length: 20 }, (_, p) =>
      page(
        `p${p}`,
        Array.from({ length: 5000 }, (_, i) =>
          i % 50 === 0
            ? `## Place ${p}-${i}, Region ${p}-${i} & Spot ${p}-${i}`
            : `body line ${i} with some words in it`,
        )
          .concat(p === 3 ? ["## Zephyr Hollow"] : [])
          .join("\n"),
      ),
    );
    const status = `heading to zephyr hollow ${"in the middle of nowhere ".repeat(12)}`.slice(
      0,
      300,
    );
    const t0 = Date.now();
    const m = whereInPages(pages, status).matches;
    expect(Date.now() - t0).toBeLessThan(3000);
    expect(m.map((x) => x.phrase)).toEqual(["Zephyr Hollow"]);
  });

  describe("one wrong letter", () => {
    it.each([
      ["a letter missing", "Stormclif Harbor"],
      ["a letter substituted", "Stormcleff Harbor"],
      ["a letter added", "Stormcliffe Harbor"],
    ])("matches %s in a word of six letters or more", (_name, status) => {
      const m = where(`near ${status} docks`, "## Stormcliff Harbor");
      expect(m.map((x) => x.phrase)).toEqual(["Stormcliff Harbor"]);
    });

    it("does not match two edits in one word", () => {
      expect(where("near Stormclaaf Harbor", "## Stormcliff Harbor")).toEqual([]);
    });

    it("gives short words no tolerance", () => {
      expect(where("near Glass Mersh", "## Glass Marsh")).toEqual([]);
      expect(where("near Glass Marsh", "## Glass Marsh")).toHaveLength(1);
    });

    it("needs both words to be six letters or more", () => {
      expect(where("near Harbo", "## Harbor")).toEqual([]);
    });

    it("lets every word of a phrase differ by one edit", () => {
      expect(where("near Stormclif Harbur", "## Stormcliff Harbor")).toHaveLength(1);
      expect(where("near Stormclif Harbxx", "## Stormcliff Harbor")).toEqual([]);
      expect(where("near Stormclif Harborage", "## Stormcliff Harborages")).toHaveLength(1);
      expect(where("near Stormclif Harboragee", "## Stormcliff Harborage")).toHaveLength(1);
    });

    it("ranks an exact match before a longer near one", () => {
      const m = where(
        "walking through Stormclif Harbor Quarter and Mock Town",
        "## Stormcliff Harbor Quarter\n## Mock Town",
      );
      expect(m.map((x) => x.heading)).toEqual(["Mock Town", "Stormcliff Harbor Quarter"]);
    });
  });

  describe("order", () => {
    it("puts a place that follows a locative word first, even when others are longer", () => {
      const text = [
        "## Sir Longnamed Character",
        "## Extraordinary Blade of Doom",
        "## Old Docks",
      ].join("\n");
      const m = where(
        "Sir Longnamed Character wields Extraordinary Blade of Doom in Old Docks",
        text,
      );
      expect(m.map((x) => x.heading)).toEqual([
        "Old Docks",
        "Extraordinary Blade of Doom",
        "Sir Longnamed Character",
      ]);
    });

    it("does not let five longer matches push the place out", () => {
      const others = [
        "Alphabetical Wanderer",
        "Bravissimo Wanderer",
        "Cinnamon Wanderer",
        "Dandelion Wanderer",
        "Evergreen Wanderer",
        "Fantastic Wanderer",
      ];
      const text = [...others, "Old Docks"].map((n) => `## ${n}`).join("\n");
      const m = where(`${others.join(" ")} at Old Docks`, text);
      expect(m).toHaveLength(5);
      expect(m[0]?.phrase).toBe("Old Docks");
    });

    it.each([
      "in",
      "at",
      "near",
      "inside",
      "outside",
      "entering",
      "exploring",
      "visiting",
      "around",
    ])("treats %s as a locative word", (word) => {
      const m = where(
        `Longer Wanderer Name ${word} Old Docks`,
        "## Longer Wanderer Name\n## Old Docks",
      );
      expect(m[0]?.phrase).toBe("Old Docks");
    });

    it("does not treat other words as locative", () => {
      const m = where(
        "Longer Wanderer Name beside Old Docks",
        "## Longer Wanderer Name\n## Old Docks",
      );
      expect(m[0]?.phrase).toBe("Longer Wanderer Name");
    });

    it("ranks a near match after a locative word before an exact one that does not follow one", () => {
      const m = where("in Stormclif Harbor and Mock Town", "## Stormcliff Harbor\n## Mock Town");
      expect(m.map((x) => x.phrase)).toEqual(["Stormcliff Harbor", "Mock Town"]);
    });

    it("ranks a locative match before an exact one", () => {
      const m = where("Ruined Keep and in Old Docks", "## Ruined Keep\n## Old Docks");
      expect(m.map((x) => x.phrase)).toEqual(["Old Docks", "Ruined Keep"]);
    });
  });

  describe("whole heading", () => {
    it("matches a heading that holds a splitting word, and outranks a shorter heading", () => {
      const m = where("on the Road to Mock Town", "## Mock Town\n## Road to Mock Town");
      expect(m.map((x) => [x.heading, x.phrase])).toEqual([
        ["Road to Mock Town", "Road to Mock Town"],
        ["Mock Town", "Mock Town"],
      ]);
    });

    it("drops leading numbers from the whole heading too", () => {
      const m = where("on the Road to Mock Town", "## 4. Road to Mock Town");
      expect(m.map((x) => x.phrase)).toEqual(["Road to Mock Town"]);
    });

    it.each(["AND", "To", "OR"])("splits at a separating word whatever its case (%s)", (word) => {
      const m = where("in Mock Village", `## Ruined Keep ${word} Mock Village`);
      expect(m.map((x) => x.phrase)).toEqual(["Mock Village"]);
    });
  });

  it.each([
    "Gold",
    "Money",
    "Score",
    "Time",
    "Lives",
    "Life",
    "Health",
    "Battle",
    "Combat",
    "Menu",
    "Mode",
    "Hard Mode",
    "Normal Mode",
    "Easy Mode",
    "Playing",
    "Paused",
    "Title",
    "Title Screen",
    "Game Over",
    "Credits",
    "Loading",
  ])("never offers the status-bar label %s", (label) => {
    expect(where(`${label} 1234 ${label.toLowerCase()}`, `## ${label}`)).toEqual([]);
  });

  it("treats composed and decomposed accents as the same, and full-width letters as plain", () => {
    expect(where("in Café Noir", "## Café Noir").map((x) => x.phrase)).toEqual(["Café Noir"]);
    expect(where("in Café Noir", "## Café Noir")).toHaveLength(1);
    expect(where("in Ｍｏｃｋ Village", "## Mock Village")).toHaveLength(1);
  });

  it("lists a heading repeated on one page once", () => {
    expect(where("in Mock Village", "## Mock Village\ntext\n## Mock Village")).toHaveLength(1);
  });

  describe("an article after the locative word", () => {
    it.each(["in the", "at a", "near an", "inside the"])(
      "ranks a place after %s first, ahead of longer exact matches",
      (lead) => {
        const m = where(
          `Wandering Merchant Guildhall ${lead} Mock Harbour`,
          "## Wandering Merchant Guildhall\n## Mock Harbour",
        );
        expect(m.map((x) => x.phrase)).toEqual(["Mock Harbour", "Wandering Merchant Guildhall"]);
      },
    );

    it("steps over one article only", () => {
      const m = where(
        "Wandering Merchant Guildhall in the the Mock Harbour",
        "## Wandering Merchant Guildhall\n## Mock Harbour",
      );
      expect(m.map((x) => x.phrase)).toEqual(["Wandering Merchant Guildhall", "Mock Harbour"]);
    });

    it("needs a locative word before the article", () => {
      const m = where(
        "Wandering Merchant Guildhall beside the Mock Harbour",
        "## Wandering Merchant Guildhall\n## Mock Harbour",
      );
      expect(m.map((x) => x.phrase)).toEqual(["Wandering Merchant Guildhall", "Mock Harbour"]);
    });

    it("leaves a heading that itself starts with The unaffected", () => {
      const text = "## Wandering Merchant Guildhall\n## The Old Docks";
      expect(
        where("Wandering Merchant Guildhall at The Old Docks", text).map((x) => x.phrase),
      ).toEqual(["The Old Docks", "Wandering Merchant Guildhall"]);
      expect(where("on The Old Docks", text).map((x) => x.phrase)).toEqual(["The Old Docks"]);
    });
  });

  describe("a near match never smuggles in a generic word", () => {
    it("drops a heading that is only a near form of a generic word", () => {
      const m = where("In Battle - Mock Harbour", "## Battles\n## Mock Harbour");
      expect(m.map((x) => x.phrase)).toEqual(["Mock Harbour"]);
    });

    it("drops a plural of a generic word", () => {
      expect(where("Entering Dungeon", "## Dungeons")).toEqual([]);
    });

    it("does not touch an exact match of a heading that is not generic", () => {
      expect(where("Entering Dungeon of Mock", "## Dungeon of Mock").map((x) => x.phrase)).toEqual([
        "Dungeon of Mock",
      ]);
    });

    it("keeps a near match whose aligned words are not generic", () => {
      expect(where("near Stormclif Harbor", "## Stormcliff Harbor")).toHaveLength(1);
    });
  });

  describe("a whole heading of generic parts", () => {
    it.each(["Notes and Tips", "Gold and Money", "Items & Equipment", "1. Notes / Tips"])(
      "is not a candidate (%s)",
      (heading) => {
        expect(
          where("notes and tips, gold and money, items & equipment, notes tips", `## ${heading}`),
        ).toEqual([]);
      },
    );

    it("still matches a heading with one real part, whole", () => {
      expect(where("on the Road to Mock Town", "## Road to Mock Town")[0]?.phrase).toBe(
        "Road to Mock Town",
      );
      expect(where("tips and Mock Town", "## Tips and Mock Town")[0]?.phrase).toBe(
        "Tips and Mock Town",
      );
    });
  });

  it("splits a heading at the full-width separators", () => {
    const heading = "\uff21\u753a\uff0cMock Harbour\uff06Old Docks";
    expect(where("in Mock Harbour", `## ${heading}`).map((x) => x.phrase)).toEqual([
      "Mock Harbour",
    ]);
    for (const [mark, a, b] of [
      ["\uff0f", "Alpha Quay", "Bravo Quay"],
      ["\uff1a", "Charlie Quay", "Delta Quay"],
      ["\uff08", "Echo Quay", "Foxtrot Quay"],
      ["\uff1b", "Golf Quay", "Hotel Quay"],
    ] as const) {
      expect(where(`in ${b}`, `## ${a}${mark}${b}\uff09`).map((x) => x.phrase)).toEqual([b]);
    }
  });

  it("picks a heading's best candidate by the same keys as the overall order", () => {
    const m = where(
      "Lantern Street Market stalls, in Old Docks",
      "## Old Docks / Lantern Street Market",
    );
    expect(m.map((x) => x.phrase)).toEqual(["Old Docks"]);
  });
});

describe("missableMarks", () => {
  const marks = (...lines: string[]): string[] => missableMarks([page("a", lines.join("\n"))]);

  it("reads the bold name of a checkbox line carrying the warning sign", () => {
    expect(marks("- [ ] **Sample Trophy** ⚠ missable in chapter 2")).toEqual(["sample trophy"]);
    expect(marks("- [x] ⚠ **Another One** done")).toEqual(["another one"]);
  });

  it("accepts the sign with the variation selector, any indent and either bullet", () => {
    expect(marks("  - [ ] **First** ⚠️", "\t* [x] **Second** ⚠")).toEqual(["first", "second"]);
  });

  it("takes the first bold span", () => {
    expect(marks("- [ ] **Alpha** then **Beta** ⚠")).toEqual(["alpha"]);
  });

  it("trims and lower-cases the name", () => {
    expect(marks("- [ ] **  Mixed CASE Name  ** ⚠")).toEqual(["mixed case name"]);
  });

  it("ignores the sign on a line that is not a checkbox", () => {
    expect(marks("**Plain** ⚠", "- **Bullet** ⚠", "| **Row** | ⚠ |", "## **Head** ⚠")).toEqual([]);
  });

  it("ignores a marked line without a bold span", () => {
    expect(marks("- [ ] No bold here ⚠")).toEqual([]);
  });

  it("ignores a bold span with no text", () => {
    expect(marks("- [ ] ** ** ⚠")).toEqual([]);
  });

  it("does not count the word missable without the sign", () => {
    expect(marks("- [ ] **Sample Trophy** missable")).toEqual([]);
  });

  it("cleans the name before lower-casing it", () => {
    expect(marks("- [ ] **⚠️ Sample Feat** — text")).toEqual(["sample feat"]);
    expect(marks("- [ ] **\u26A0 Plain Sign** ⚠")).toEqual(["plain sign"]);
    expect(marks("- [ ] ** ⚠  ⚠️  Twice ** x")).toEqual(["twice"]);
    expect(marks("- [ ] **[Linked Name](/doc/abc)** ⚠")).toEqual(["linked name"]);
    expect(marks("- [ ] **`Code` Name** ⚠")).toEqual(["code name"]);
    expect(marks("- [ ] **Spaced \t  Out   Name** ⚠")).toEqual(["spaced out name"]);
  });

  it("ignores a name that is empty after cleaning", () => {
    expect(marks("- [ ] **⚠️** ⚠", "- [ ] **` `** ⚠", "- [ ] **[](/doc/a)** ⚠")).toEqual([]);
  });

  it("collapses duplicates, keeping first-seen order, across pages", () => {
    const pages = [
      page("a", "- [ ] **Beta** ⚠\n- [ ] **Alpha** ⚠"),
      page("b", "- [x] **BETA** ⚠\n- [ ] **Gamma** ⚠"),
    ];
    expect(missableMarks(pages)).toEqual(["beta", "alpha", "gamma"]);
  });

  it("handles CRLF line endings", () => {
    expect(missableMarks([page("a", "- [ ] **Crlf** ⚠\r\n- [ ] **Two** ⚠\r\n")])).toEqual([
      "crlf",
      "two",
    ]);
  });
});

describe("checkboxProgress", () => {
  it("counts ticked and unticked boxes, nested, with either bullet and either case", () => {
    const text = [
      "# Chapter",
      "- [ ] one",
      "- [x] two",
      "  - [ ] nested",
      "\t* [X] starred",
      "* [ ] star open",
      "plain line [x]",
      "1. [x] numbered is not a checkbox line",
    ].join("\n");
    expect(checkboxProgress([page("a", text)])).toEqual({
      pages: [{ url: "/doc/a", completed: 2, total: 5 }],
    });
  });

  it("leaves out a page with no checkbox and keeps the pages' order", () => {
    const r = checkboxProgress([
      page("b", "- [x] one"),
      page("c", "just text\n- a bullet"),
      page("a", "- [ ] one\r\n- [ ] two"),
    ]);
    expect(r.pages).toEqual([
      { url: "/doc/b", completed: 1, total: 1 },
      { url: "/doc/a", completed: 0, total: 2 },
    ]);
  });

  it("answers an empty list for no pages", () => {
    expect(checkboxProgress([])).toEqual({ pages: [] });
  });
});

describe("GuidePageService", () => {
  type Ref = { id: string; title: string; url: string };
  const ref = (id: string): Ref => ({ id, title: `Page ${id}`, url: `/doc/${id}` });

  function setup(
    over: {
      hubs?: Record<string, string[]>;
      texts?: Record<string, string>;
      failing?: Set<string>;
    } = {},
  ) {
    const hubs = over.hubs ?? { h1: ["a", "b"] };
    const texts = over.texts ?? { a: "# Intro\nalpha needle", b: "- [ ] **Beta** ⚠\nbeta needle" };
    const failing = over.failing ?? new Set<string>();
    const state = {
      clock: 1_000_000,
      loads: [] as string[],
      active: 0,
      maxActive: 0,
      /** While set, every page fetch waits for it (a hung wiki). */
      gate: null as Promise<void> | null,
      timers: [] as { fn: () => void; ms: number; cancelled: boolean }[],
    };
    const index = {
      pageRefs: (hubId: string): Ref[] | null => (hubs[hubId] ? hubs[hubId].map(ref) : null),
    };
    const source = {
      docText: async (id: string): Promise<string> => {
        state.loads.push(id);
        state.active += 1;
        state.maxActive = Math.max(state.maxActive, state.active);
        await new Promise((r) => setTimeout(r, 1));
        if (state.gate) await state.gate;
        state.active -= 1;
        if (failing.has(id)) throw new Error("upstream said: secret-token-123");
        return texts[id] ?? "";
      },
    };
    const make = (opts: Partial<ConstructorParameters<typeof GuidePageService>[0]> = {}) =>
      new GuidePageService({
        index,
        source,
        now: () => state.clock,
        setTimer: (fn, ms) => {
          const t = { fn, ms, cancelled: false };
          state.timers.push(t);
          return () => {
            t.cancelled = true;
          };
        },
        ...opts,
      });
    return { state, make, failing, texts, hubs };
  }

  it("finds text across a hub's pages and reads its marks", async () => {
    const { make } = setup();
    const svc = make();
    const found = await svc.find("h1", "NEEDLE");
    expect(found?.matches.map((m) => [m.pageUrl, m.heading, m.snippet])).toEqual([
      ["/doc/a", "Intro", "alpha needle"],
      ["/doc/b", null, "beta needle"],
    ]);
    expect(await svc.marks("h1")).toEqual({ missable: ["beta"] });
  });

  it("answers null for an unknown hub", async () => {
    const { make, state } = setup();
    const svc = make();
    expect(await svc.find("nope", "needle")).toBeNull();
    expect(await svc.marks("nope")).toBeNull();
    expect(state.loads).toEqual([]);
  });

  it("returns a hub's page texts from the same cache as find and marks", async () => {
    const { make, state } = setup();
    const svc = make();
    expect(await svc.texts("h1")).toEqual([
      { id: "a", title: "Page a", url: "/doc/a", text: "# Intro\nalpha needle" },
      { id: "b", title: "Page b", url: "/doc/b", text: "- [ ] **Beta** ⚠\nbeta needle" },
    ]);
    await svc.marks("h1");
    expect(state.loads).toEqual(["a", "b"]);
  });

  it("answers null from texts for an unknown hub", async () => {
    const { make, state } = setup();
    expect(await make().texts("nope")).toBeNull();
    expect(state.loads).toEqual([]);
  });

  describe("guideTexts", () => {
    it("says a hub's pages are complete when every one has text, from the same cache", async () => {
      const { make, state } = setup();
      const svc = make();
      const loaded = await svc.guideTexts("h1");
      expect(loaded?.complete).toBe(true);
      expect(loaded?.pages).toEqual(await svc.texts("h1"));
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("says they are not complete when a page failed to load", async () => {
      const { make, failing } = setup();
      failing.add("b");
      const loaded = await make().guideTexts("h1");
      expect(loaded?.complete).toBe(false);
      expect(loaded?.pages.map((p) => p.id)).toEqual(["a"]);
    });

    it("stays complete when a page that fails now is held from an earlier load", async () => {
      const { make, state, failing } = setup();
      const svc = make({ ttlMs: 60_000 });
      await svc.guideTexts("h1");
      failing.add("b");
      state.clock += 60_000;
      await svc.guideTexts("h1"); // Served from the held copy; the refresh runs behind it.
      await Promise.resolve();
      const loaded = await svc.guideTexts("h1");
      expect(loaded?.complete).toBe(true);
      expect(loaded?.pages.map((p) => p.id)).toEqual(["a", "b"]);
    });

    it("is not complete without an Outline client, null for an unknown hub, and rejects as texts does", async () => {
      const { make, state, failing } = setup();
      expect(await make({ source: null }).guideTexts("h1")).toEqual({ pages: [], complete: false });
      expect(await make().guideTexts("nope")).toBeNull();
      expect(state.loads).toEqual([]);
      failing.add("a");
      failing.add("b");
      await expect(make().guideTexts("h1")).rejects.toThrow("guide pages unavailable");
    });
  });

  describe("onLoad", () => {
    type Seen = [hubId: string, ids: string[], complete: boolean];
    const listener = (seen: Seen[]) => (hubId: string, pages: PageText[], complete: boolean) => {
      seen.push([hubId, pages.map((p) => p.id), complete]);
    };

    it("is told of each load of a hub's pages, and not of an answer from the cache", async () => {
      const { make, state } = setup();
      const seen: Seen[] = [];
      const svc = make({ ttlMs: 60_000, onLoad: listener(seen) });
      await svc.texts("h1");
      await svc.marks("h1");
      expect(seen).toEqual([["h1", ["a", "b"], true]]);
      state.clock += 60_000;
      await svc.texts("h1"); // The held copy; the reload runs behind it.
      await vi.waitFor(() => expect(seen).toHaveLength(2));
      expect(seen[1]).toEqual(["h1", ["a", "b"], true]);
    });

    it("is told when a page is missing", async () => {
      const { make, failing } = setup();
      failing.add("b");
      const seen: Seen[] = [];
      await make({ onLoad: listener(seen) }).texts("h1");
      expect(seen).toEqual([["h1", ["a"], false]]);
    });

    it("is not told of a load that got no page at all", async () => {
      const { make, failing } = setup();
      failing.add("a");
      failing.add("b");
      const seen: Seen[] = [];
      await expect(make({ onLoad: listener(seen) }).texts("h1")).rejects.toThrow();
      expect(seen).toEqual([]);
    });

    it("keeps the load when the listener throws", async () => {
      const { make } = setup();
      const svc = make({
        onLoad: () => {
          throw new Error("listener broke");
        },
      });
      expect((await svc.texts("h1"))?.map((p) => p.id)).toEqual(["a", "b"]);
      expect((await svc.guideTexts("h1"))?.complete).toBe(true);
    });
  });

  it("serves from the cache within the TTL and reloads after it", async () => {
    const { make, state } = setup();
    const svc = make({ ttlMs: 60_000 });
    await svc.find("h1", "needle");
    await svc.marks("h1");
    state.clock += 59_999;
    await svc.find("h1", "other");
    expect(state.loads).toEqual(["a", "b"]);
    state.clock += 1;
    await svc.find("h1", "needle");
    expect(state.loads).toEqual(["a", "b", "a", "b"]);
  });

  it("defaults to a ten minute TTL", async () => {
    const { make, state } = setup();
    const svc = make();
    await svc.marks("h1");
    state.clock += 10 * 60_000 - 1;
    await svc.marks("h1");
    expect(state.loads).toHaveLength(2);
    state.clock += 1;
    await svc.marks("h1");
    expect(state.loads).toHaveLength(4);
  });

  it("shares one load between concurrent requests", async () => {
    const { make, state } = setup();
    const svc = make();
    const [a, b, c] = await Promise.all([
      svc.find("h1", "needle"),
      svc.find("h1", "alpha"),
      svc.marks("h1"),
    ]);
    expect(a?.matches).toHaveLength(2);
    expect(b?.matches).toHaveLength(1);
    expect(c).toEqual({ missable: ["beta"] });
    expect(state.loads).toEqual(["a", "b"]);
  });

  it("loads at most `concurrency` pages at a time, four by default", async () => {
    const ids = Array.from({ length: 10 }, (_, i) => `p${i}`);
    const four = setup({ hubs: { h1: ids } });
    await four.make().marks("h1");
    expect(four.state.loads).toHaveLength(10);
    expect(four.state.maxActive).toBe(4);

    const two = setup({ hubs: { h1: ids } });
    await two.make({ concurrency: 2 }).marks("h1");
    expect(two.state.maxActive).toBe(2);
  });

  it("skips a page that fails and serves the rest", async () => {
    const { make } = setup({ failing: new Set(["a"]) });
    const found = await make().find("h1", "needle");
    expect(found?.matches.map((m) => m.pageUrl)).toEqual(["/doc/b"]);
  });

  it("rejects when every page fails and no copy is held, without upstream text", async () => {
    const { make } = setup({ failing: new Set(["a", "b"]) });
    const err = await make()
      .find("h1", "needle")
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(Error);
    expect((err as Error).message).not.toContain("secret-token-123");
  });

  it("serves the held copy when a refresh fails entirely", async () => {
    const { make, state, failing } = setup();
    const svc = make({ ttlMs: 1000 });
    await svc.find("h1", "needle");
    failing.add("a").add("b");
    state.clock += 5000;
    const again = await svc.find("h1", "needle");
    expect(again?.matches).toHaveLength(2);
    expect(state.loads).toEqual(["a", "b", "a", "b"]);
  });

  it("refuses the seventh hub load in a minute and serves a held copy instead", async () => {
    const hubs = Object.fromEntries(Array.from({ length: 8 }, (_, i) => [`h${i}`, [`p${i}`]]));
    const { make, state } = setup({ hubs, texts: { p0: "needle zero" } });
    const svc = make({ ttlMs: 1000, maxHubs: 20 });
    for (let i = 0; i < 6; i += 1) await svc.find(`h${i}`, "needle");
    expect(state.loads).toHaveLength(6);

    // No copy of the seventh hub: refused.
    await expect(svc.find("h6", "needle")).rejects.toThrow();
    expect(state.loads).toHaveLength(6);

    // A held (now expired) copy is served rather than refused.
    state.clock += 5000;
    const stale = await svc.find("h0", "needle");
    expect(stale?.matches.map((m) => m.snippet)).toEqual(["needle zero"]);
    expect(state.loads).toHaveLength(6);

    // The window rolls: a minute on, the earlier loads no longer count.
    state.clock += 60_000;
    await svc.find("h6", "needle");
    expect(state.loads).toHaveLength(7);
  });

  it("does not spend a slot on a refused request or a cached answer", async () => {
    const hubs = Object.fromEntries(Array.from({ length: 4 }, (_, i) => [`h${i}`, [`p${i}`]]));
    const { make, state } = setup({ hubs });
    const svc = make({ maxLoadsPerMinute: 2, maxHubs: 20 });
    await svc.find("h0", "x");
    await svc.find("h1", "x");
    for (let i = 0; i < 5; i += 1) {
      await svc.find("h0", "x");
      await expect(svc.find("h2", "x")).rejects.toThrow();
    }
    state.clock += 60_000;
    await svc.find("h2", "x");
    expect(state.loads).toEqual(["p0", "p1", "p2"]);
  });

  it("counts a failed load against the limit", async () => {
    const { make, state } = setup({ failing: new Set(["a", "b"]) });
    const svc = make({ maxLoadsPerMinute: 2 });
    await expect(svc.find("h1", "x")).rejects.toThrow();
    await expect(svc.find("h1", "x")).rejects.toThrow();
    await expect(svc.find("h1", "x")).rejects.toThrow();
    expect(state.loads).toHaveLength(4);
  });

  it("keeps at most maxHubs hubs, evicting the oldest first", async () => {
    const hubs = Object.fromEntries(Array.from({ length: 3 }, (_, i) => [`h${i}`, [`p${i}`]]));
    const { make, state } = setup({ hubs });
    const svc = make({ maxHubs: 2 });
    await svc.find("h0", "x");
    await svc.find("h1", "x");
    await svc.find("h2", "x");
    expect(state.loads).toEqual(["p0", "p1", "p2"]);
    await svc.find("h1", "x");
    await svc.find("h2", "x");
    expect(state.loads).toHaveLength(3);
    await svc.find("h0", "x");
    expect(state.loads).toEqual(["p0", "p1", "p2", "p0"]);
  });

  it("answers empty for a known hub when there is no source", async () => {
    const svc = new GuidePageService({
      index: { pageRefs: (id) => (id === "h1" ? [ref("a")] : null) },
      source: null,
    });
    expect(await svc.find("h1", "needle")).toEqual({ matches: [], truncated: false });
    expect(await svc.marks("h1")).toEqual({ missable: [] });
    expect(await svc.find("nope", "needle")).toBeNull();
    expect(await svc.marks("nope")).toBeNull();
  });

  it("does not load anything for an empty query", async () => {
    const { make, state } = setup();
    expect(await make().find("h1", "  ")).toEqual({ matches: [], truncated: false });
    expect(state.loads).toEqual([]);
  });

  it("answers empty for a hub with no pages without loading or spending a slot", async () => {
    const { make, state } = setup({ hubs: { h1: [] } });
    const svc = make({ maxLoadsPerMinute: 1 });
    expect(await svc.marks("h1")).toEqual({ missable: [] });
    expect(await svc.find("h1", "needle")).toEqual({ matches: [], truncated: false });
    expect(state.loads).toEqual([]);
  });

  describe("a slow wiki", () => {
    const settle = () => new Promise((r) => setTimeout(r, 20));
    const hang = (state: { gate: Promise<void> | null }): (() => void) => {
      let release = () => {};
      state.gate = new Promise<void>((r) => {
        release = r;
      });
      return () => {
        state.gate = null;
        release();
      };
    };

    it("answers an expired copy at once and refreshes in the background", async () => {
      const { make, state, texts } = setup();
      const svc = make({ ttlMs: 1000 });
      await svc.find("h1", "needle");
      state.clock += 5000;
      texts.a = "# Intro\nalpha needle changed";
      const release = hang(state);
      const quick = await svc.find("h1", "alpha");
      expect(quick?.matches[0]?.snippet).toBe("alpha needle");
      expect(state.loads).toEqual(["a", "b", "a", "b"]);
      // Still refreshing: more requests share it and are answered from the copy.
      await svc.marks("h1");
      expect(state.loads).toHaveLength(4);
      release();
      await settle();
      expect((await svc.find("h1", "alpha"))?.matches[0]?.snippet).toBe("alpha needle changed");
      expect(state.loads).toHaveLength(4);
    });

    it("keeps the held copy when the background refresh fails, without an unhandled rejection", async () => {
      const { make, state, failing } = setup();
      const svc = make({ ttlMs: 1000 });
      await svc.find("h1", "needle");
      failing.add("a").add("b");
      state.clock += 5000;
      expect((await svc.find("h1", "needle"))?.matches).toHaveLength(2);
      await settle();
      expect((await svc.find("h1", "needle"))?.matches).toHaveLength(2);
    });

    it("does nothing in the background when the limiter refuses", async () => {
      const { make, state } = setup();
      const svc = make({ ttlMs: 1000, maxLoadsPerMinute: 1 });
      await svc.find("h1", "needle");
      state.clock += 5000;
      expect((await svc.find("h1", "needle"))?.matches).toHaveLength(2);
      await settle();
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("makes a request with no copy wait at most the deadline, while the load carries on", async () => {
      const { make, state } = setup();
      const svc = make();
      const release = hang(state);
      const first = svc.find("h1", "needle");
      const second = svc.marks("h1");
      const rejected = Promise.all([
        first.then(
          () => "ok",
          (e: unknown) => (e as Error).message,
        ),
        second.then(
          () => "ok",
          (e: unknown) => (e as Error).message,
        ),
      ]);
      await settle();
      const timers = state.timers.filter((t) => !t.cancelled);
      expect(timers.map((t) => t.ms)).toEqual([6000, 6000]);
      for (const t of timers) t.fn();
      const results = await rejected;
      expect(results[0]).not.toBe("ok");
      expect(results[1]).not.toBe("ok");
      expect(results.join(" ")).not.toContain("secret");
      expect(state.loads).toEqual(["a", "b"]);

      release();
      await settle();
      // The load finished in the background and filled the cache.
      expect((await svc.find("h1", "needle"))?.matches).toHaveLength(2);
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("answers a request that beats the deadline and cancels its timer", async () => {
      const { make, state } = setup();
      const svc = make({ loadDeadlineMs: 1234 });
      expect((await svc.find("h1", "needle"))?.matches).toHaveLength(2);
      expect(state.timers.map((t) => [t.ms, t.cancelled])).toEqual([[1234, true]]);
    });

    it("does not let a load that fails after the deadline become an unhandled rejection", async () => {
      const { make, state, failing } = setup({ failing: new Set(["a", "b"]) });
      const svc = make();
      const release = hang(state);
      const pending = svc.find("h1", "needle").catch((e: unknown) => (e as Error).message);
      await settle();
      for (const t of state.timers) t.fn();
      await pending;
      release();
      await settle();
      expect(failing.size).toBe(2);
    });
  });

  describe("partial loads", () => {
    const settle = () => new Promise((r) => setTimeout(r, 20));

    it("keeps the held text of a page the refresh lost, and treats the result as complete", async () => {
      const { make, state, failing } = setup();
      const svc = make({ ttlMs: 10_000, partialTtlMs: 100 });
      await svc.find("h1", "needle");
      state.clock += 10_000;
      failing.add("a");
      await svc.find("h1", "needle");
      await settle();
      state.clock += 5000;
      const found = await svc.find("h1", "needle");
      expect(found?.matches.map((m) => m.snippet)).toEqual(["alpha needle", "beta needle"]);
      expect(await svc.marks("h1")).toEqual({ missable: ["beta"] });
      // Complete, so the full TTL applies: no reload 5 s later.
      expect(state.loads).toHaveLength(4);
    });

    it("caches a result still missing a page only for partialTtlMs", async () => {
      const { make, state, failing } = setup({ failing: new Set(["a"]) });
      const svc = make({ ttlMs: 600_000, partialTtlMs: 60_000 });
      expect((await svc.find("h1", "needle"))?.matches.map((m) => m.pageUrl)).toEqual(["/doc/b"]);
      state.clock += 59_999;
      await svc.find("h1", "needle");
      expect(state.loads).toEqual(["a", "b"]);
      failing.clear();
      state.clock += 1;
      // Expired: the partial copy answers at once and the retry runs behind it.
      await svc.find("h1", "needle");
      await settle();
      expect(state.loads).toEqual(["a", "b", "a", "b"]);
      const full = await svc.find("h1", "needle");
      expect(full?.matches.map((m) => m.pageUrl)).toEqual(["/doc/a", "/doc/b"]);
      state.clock += 540_000;
      await svc.find("h1", "needle");
      expect(state.loads).toHaveLength(4);
    });

    it("defaults the partial TTL to a minute", async () => {
      const { make, state } = setup({ failing: new Set(["a"]) });
      const svc = make();
      await svc.find("h1", "needle");
      state.clock += 59_999;
      await svc.find("h1", "needle");
      expect(state.loads).toHaveLength(2);
      state.clock += 1;
      await svc.find("h1", "needle");
      expect(state.loads).toHaveLength(4);
    });

    it("does not call a load that fetched nothing complete just because a copy fills every page", async () => {
      const { make, state, failing } = setup();
      const svc = make({ ttlMs: 1000 });
      await svc.find("h1", "needle");
      failing.add("a").add("b");
      state.clock += 5000;
      await svc.find("h1", "needle");
      await settle();
      // The failed refresh left the old copy (and its age) alone, so the next request retries.
      await svc.find("h1", "needle");
      await settle();
      expect(state.loads).toHaveLength(6);
    });
  });

  describe("memory bound", () => {
    it("evicts the oldest hubs first when held text exceeds maxChars, never the one just stored", async () => {
      const hubs = Object.fromEntries(Array.from({ length: 4 }, (_, i) => [`h${i}`, [`p${i}`]]));
      const texts = Object.fromEntries(
        Array.from({ length: 4 }, (_, i) => [`p${i}`, "x".repeat(10)]),
      );
      const { make, state } = setup({ hubs, texts });
      const svc = make({ maxChars: 25 });
      for (const h of ["h0", "h1", "h2", "h3"]) await svc.find(h, "x");
      expect(state.loads).toEqual(["p0", "p1", "p2", "p3"]);
      await svc.find("h3", "x");
      await svc.find("h2", "x");
      expect(state.loads).toHaveLength(4);
      await svc.find("h0", "x");
      expect(state.loads).toHaveLength(5);
    });

    it("keeps a single hub larger than maxChars", async () => {
      const { make, state } = setup({ texts: { a: "x".repeat(100), b: "y".repeat(100) } });
      const svc = make({ maxChars: 10 });
      await svc.find("h1", "x");
      await svc.find("h1", "x");
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("holds 24 hubs by default", async () => {
      const hubs = Object.fromEntries(Array.from({ length: 25 }, (_, i) => [`h${i}`, [`p${i}`]]));
      const { make, state } = setup({ hubs });
      const svc = make({ maxLoadsPerMinute: 100 });
      for (let i = 0; i < 25; i += 1) await svc.find(`h${i}`, "x");
      expect(state.loads).toHaveLength(25);
      await svc.find("h1", "x");
      expect(state.loads).toHaveLength(25);
      await svc.find("h0", "x");
      expect(state.loads).toHaveLength(26);
    });
  });

  describe("where", () => {
    const texts = { a: "# Mock Village\nbody", b: "## Ruined Keep\n- [ ] item" };

    it("answers null for an unknown hub without loading", async () => {
      const { make, state } = setup({ texts });
      expect(await make().where("nope", "in Mock Village")).toBeNull();
      expect(state.loads).toEqual([]);
    });

    it("answers no matches for an empty status without loading", async () => {
      const { make, state } = setup({ texts });
      expect(await make().where("h1", "  ")).toEqual({ matches: [] });
      expect(state.loads).toEqual([]);
    });

    it("finds headings in the hub's pages", async () => {
      const { make } = setup({ texts });
      const r = await make().where("h1", "Inside the ruined keep");
      expect(r?.matches.map((m) => [m.pageUrl, m.heading, m.phrase])).toEqual([
        ["/doc/b", "Ruined Keep", "Ruined Keep"],
      ]);
    });

    it("uses the cache like find does", async () => {
      const { make, state } = setup({ texts });
      const svc = make();
      await svc.find("h1", "item");
      await svc.where("h1", "mock village");
      await svc.where("h1", "ruined keep");
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("keeps the ordinary lifetime: a copy five minutes old is served with no load", async () => {
      const { make, state } = setup({ texts });
      const svc = make();
      await svc.find("h1", "item");
      state.clock += 5 * 60_000;
      await svc.where("h1", "in mock village");
      await new Promise((r) => setTimeout(r, 20));
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("rejects, without upstream text, when nothing can be loaded", async () => {
      const { make } = setup({ texts, failing: new Set(["a", "b"]) });
      const err = await make()
        .where("h1", "mock village")
        .catch((e: unknown) => e as Error);
      expect(err).toBeInstanceOf(Error);
      expect((err as Error).message).not.toContain("secret");
    });
  });

  describe("progress", () => {
    const settle = () => new Promise((r) => setTimeout(r, 20));
    const hang = (state: { gate: Promise<void> | null }): (() => void) => {
      let release = () => {};
      state.gate = new Promise<void>((r) => {
        release = r;
      });
      return () => {
        state.gate = null;
        release();
      };
    };
    const texts = () => ({ a: "- [ ] one\n- [x] two", b: "- [x] three" });
    const counts = (r: { pages: { url: string; completed: number; total: number }[] } | null) =>
      r?.pages.map((p) => `${p.url} ${p.completed}/${p.total}`);

    it("answers null for an unknown hub without loading", async () => {
      const { make, state } = setup({ texts: texts() });
      expect(await make().progress("nope")).toBeNull();
      expect(state.loads).toEqual([]);
    });

    it("answers an empty list for a hub with no pages or no source", async () => {
      const { make, state } = setup({ hubs: { h1: [] } });
      expect(await make().progress("h1")).toEqual({ pages: [] });
      expect(await make({ source: null }).progress("h1")).toEqual({ pages: [] });
      expect(state.loads).toEqual([]);
    });

    it("counts the boxes of each page, in guide order", async () => {
      const { make } = setup({ texts: texts() });
      expect(counts(await make().progress("h1"))).toEqual(["/doc/a 1/2", "/doc/b 1/1"]);
    });

    it("serves a copy younger than a minute without a load", async () => {
      const { make, state, texts: held } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      held.a = "- [x] one\n- [x] two";
      state.clock += 59_999;
      expect(counts(await svc.progress("h1"))).toEqual(["/doc/a 1/2", "/doc/b 1/1"]);
      await settle();
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("serves an older copy at once and refreshes behind it, ignoring the ten minute lifetime", async () => {
      const { make, state, texts: held } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      held.a = "- [x] one\n- [x] two";
      state.clock += 60_000;
      const release = hang(state);
      expect(counts(await svc.progress("h1"))).toEqual(["/doc/a 1/2", "/doc/b 1/1"]);
      expect(state.loads).toEqual(["a", "b", "a", "b"]);
      // One refresh at a time.
      await svc.progress("h1");
      expect(state.loads).toHaveLength(4);
      release();
      await settle();
      expect(counts(await svc.progress("h1"))).toEqual(["/doc/a 2/2", "/doc/b 1/1"]);
      expect(state.loads).toHaveLength(4);
    });

    it("does not wait for the background refresh or touch the deadline timer", async () => {
      const { make, state } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      state.clock += 120_000;
      const release = hang(state);
      const before = state.timers.length;
      await svc.progress("h1");
      expect(state.timers).toHaveLength(before);
      release();
      await settle();
    });

    it("waits for a load when asked to refresh and answers from the new copy", async () => {
      const { make, state, texts: held } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      held.b = "- [x] three\n- [ ] four";
      state.clock += 5_000;
      expect(counts(await svc.progress("h1", { refresh: true }))).toEqual([
        "/doc/a 1/2",
        "/doc/b 1/2",
      ]);
      expect(state.loads).toHaveLength(4);
      // The new copy is now the held one.
      expect(counts(await svc.progress("h1"))).toEqual(["/doc/a 1/2", "/doc/b 1/2"]);
      expect(state.loads).toHaveLength(4);
    });

    it("does not reload for a refresh when the copy is younger than five seconds", async () => {
      const { make, state, texts: held } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      held.a = "";
      state.clock += 4_999;
      expect(counts(await svc.progress("h1", { refresh: true }))).toEqual([
        "/doc/a 1/2",
        "/doc/b 1/1",
      ]);
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("treats refresh: false like no refresh", async () => {
      const { make, state } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      state.clock += 30_000;
      await svc.progress("h1", { refresh: false });
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("joins a refresh already running instead of starting another", async () => {
      const { make, state, texts: held } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      held.a = "- [x] one\n- [x] two";
      state.clock += 61_000;
      const release = hang(state);
      await svc.progress("h1"); // starts the background refresh
      const waiting = svc.progress("h1", { refresh: true });
      await settle();
      release();
      expect(counts(await waiting)).toEqual(["/doc/a 2/2", "/doc/b 1/1"]);
      expect(state.loads).toHaveLength(4);
    });

    it("answers from the held copy when the limiter refuses a refresh", async () => {
      const { make, state, texts: held } = setup({ texts: texts() });
      const svc = make({ maxLoadsPerMinute: 1 });
      await svc.progress("h1");
      held.a = "";
      state.clock += 10_000;
      expect(counts(await svc.progress("h1", { refresh: true }))).toEqual([
        "/doc/a 1/2",
        "/doc/b 1/1",
      ]);
      expect(state.loads).toEqual(["a", "b"]);
    });

    it("answers from the held copy when the refresh fails", async () => {
      const { make, state, failing } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      failing.add("a").add("b");
      state.clock += 10_000;
      expect(counts(await svc.progress("h1", { refresh: true }))).toEqual([
        "/doc/a 1/2",
        "/doc/b 1/1",
      ]);
      expect(state.loads).toHaveLength(4);
    });

    it("answers from the held copy when the refresh outlasts the deadline", async () => {
      const { make, state } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      state.clock += 10_000;
      const release = hang(state);
      const pending = svc.progress("h1", { refresh: true });
      await settle();
      const timers = state.timers.filter((t) => !t.cancelled);
      expect(timers.map((t) => t.ms)).toEqual([6000]);
      timers[0]?.fn();
      expect(counts(await pending)).toEqual(["/doc/a 1/2", "/doc/b 1/1"]);
      release();
      await settle();
    });

    it("loads like find when no copy is held, refresh or not", async () => {
      const { make, state } = setup({ texts: texts() });
      expect(counts(await make().progress("h1", { refresh: true }))).toEqual([
        "/doc/a 1/2",
        "/doc/b 1/1",
      ]);
      expect(state.loads).toEqual(["a", "b"]);
      expect(state.timers.map((t) => t.ms)).toEqual([6000]);
    });

    it("rejects, without upstream text, when no copy is held and nothing loads", async () => {
      const { make } = setup({ texts: texts(), failing: new Set(["a", "b"]) });
      for (const opts of [undefined, { refresh: true }]) {
        const err = await make()
          .progress("h1", opts)
          .catch((e: unknown) => e as Error);
        expect(err).toBeInstanceOf(Error);
        expect((err as Error).message).not.toContain("secret");
      }
    });

    it("rejects when the limiter refuses and no copy is held", async () => {
      const { make } = setup({ texts: texts() });
      const svc = make({ maxLoadsPerMinute: 0 });
      await expect(svc.progress("h1")).rejects.toThrow();
    });

    it("honours progressTtlMs and refreshMinAgeMs", async () => {
      const { make, state } = setup({ texts: texts() });
      const svc = make({ progressTtlMs: 1_000, refreshMinAgeMs: 100 });
      await svc.progress("h1");
      state.clock += 99;
      await svc.progress("h1", { refresh: true });
      expect(state.loads).toHaveLength(2);
      state.clock += 1;
      await svc.progress("h1", { refresh: true });
      expect(state.loads).toHaveLength(4);
      state.clock += 1_000;
      await svc.progress("h1");
      await settle();
      expect(state.loads).toHaveLength(6);
    });

    it("leaves find and marks freshness unchanged", async () => {
      const { make, state } = setup({ texts: texts() });
      const svc = make();
      await svc.find("h1", "one");
      state.clock += 5 * 60_000;
      await svc.find("h1", "one");
      await svc.marks("h1");
      await settle();
      expect(state.loads).toEqual(["a", "b"]);
      state.clock += 5 * 60_000;
      await svc.find("h1", "one"); // ten minutes: expired, answered at once, refreshed behind
      await settle();
      expect(state.loads).toHaveLength(4);
    });

    describe("freshness loads leave room for first loads", () => {
      const hubs = Object.fromEntries(Array.from({ length: 6 }, (_, i) => [`h${i}`, [`p${i}`]]));
      const only = { p0: "- [ ] x", p1: "- [ ] x", p2: "- [ ] x", p3: "- [ ] x" };

      it("does not start a freshness load once four loads have started in the minute", async () => {
        const { make, state } = setup({ hubs, texts: only });
        const svc = make({ progressTtlMs: 1_000 });
        for (const h of ["h0", "h1", "h2", "h3"]) await svc.progress(h);
        state.clock += 2_000;
        expect(counts(await svc.progress("h0"))).toEqual(["/doc/p0 0/1"]); // background: refused
        await settle();
        // Old enough (8 s, over the 5 s minimum) for a requested refresh to try a load.
        state.clock += 6_000;
        expect(counts(await svc.progress("h0", { refresh: true }))).toEqual(["/doc/p0 0/1"]);
        expect(state.loads).toEqual(["p0", "p1", "p2", "p3"]);
        // Two slots remain for first loads of other hubs.
        await svc.find("h4", "x");
        await svc.find("h5", "x");
        expect(state.loads).toEqual(["p0", "p1", "p2", "p3", "p4", "p5"]);
      });

      it("starts one while fewer than four have started", async () => {
        const { make, state } = setup({ hubs, texts: only });
        const svc = make({ progressTtlMs: 1_000 });
        for (const h of ["h0", "h1", "h2"]) await svc.progress(h);
        state.clock += 2_000;
        await svc.progress("h0");
        await settle();
        expect(state.loads).toEqual(["p0", "p1", "p2", "p0"]);
        // Four loads have started: a requested refresh of a copy over five seconds old is refused.
        state.clock += 6_000;
        await svc.progress("h1", { refresh: true });
        expect(state.loads).toEqual(["p0", "p1", "p2", "p0"]);
      });

      it("starts a requested refresh while fewer than four have started", async () => {
        const { make, state } = setup({ hubs, texts: only });
        const svc = make({ progressTtlMs: 1_000 });
        for (const h of ["h0", "h1", "h2"]) await svc.progress(h);
        state.clock += 6_000;
        expect(counts(await svc.progress("h0", { refresh: true }))).toEqual(["/doc/p0 0/1"]);
        expect(state.loads).toEqual(["p0", "p1", "p2", "p0"]);
      });

      it("does not hold the ten minute reload by find to the reserve", async () => {
        const { make, state } = setup({ hubs, texts: only });
        const svc = make({ ttlMs: 1_000 });
        for (const h of ["h0", "h1", "h2", "h3"]) await svc.find(h, "x");
        state.clock += 2_000;
        await svc.find("h0", "x");
        await settle();
        expect(state.loads).toEqual(["p0", "p1", "p2", "p3", "p0"]);
      });

      it("keeps two slots whatever maxLoadsPerMinute is", async () => {
        const { make, state } = setup({ hubs, texts: only });
        const svc = make({ progressTtlMs: 1_000, maxLoadsPerMinute: 3 });
        await svc.progress("h0");
        await svc.progress("h1");
        state.clock += 2_000;
        await svc.progress("h0");
        await settle();
        expect(state.loads).toEqual(["p0", "p1"]);
      });
    });

    describe("freshness attempts are spaced", () => {
      const held = () => ({ a: "- [ ] one\n- [x] two", b: "- [x] three" });

      it("does not retry a failing wiki on every poll", async () => {
        const { make, state, failing } = setup({ texts: held() });
        const svc = make();
        await svc.progress("h1");
        failing.add("a").add("b");
        state.clock += 61_000;
        await svc.progress("h1");
        await settle();
        expect(state.loads).toHaveLength(4);
        state.clock += 1_000;
        expect(counts(await svc.progress("h1"))).toEqual(["/doc/a 1/2", "/doc/b 1/1"]);
        await settle();
        expect(state.loads).toHaveLength(4);
        state.clock += 58_999; // 59.999 s after the attempt
        await svc.progress("h1");
        await settle();
        expect(state.loads).toHaveLength(4);
        state.clock += 1_001; // 61 s after the attempt
        await svc.progress("h1");
        await settle();
        expect(state.loads).toHaveLength(6);
      });

      it("counts a successful refresh as an attempt too", async () => {
        const { make, state } = setup({ texts: held() });
        const svc = make({ progressTtlMs: 1_000 });
        await svc.progress("h1");
        state.clock += 1_000;
        await svc.progress("h1");
        await settle();
        expect(state.loads).toHaveLength(4);
        state.clock += 999;
        await svc.progress("h1");
        await settle();
        expect(state.loads).toHaveLength(4);
      });

      it("starts one load for two refreshes within five seconds of a failed attempt", async () => {
        const { make, state, failing } = setup({ texts: held() });
        const svc = make();
        await svc.progress("h1");
        failing.add("a").add("b");
        state.clock += 10_000;
        expect(counts(await svc.progress("h1", { refresh: true }))).toEqual([
          "/doc/a 1/2",
          "/doc/b 1/1",
        ]);
        expect(state.loads).toHaveLength(4);
        state.clock += 4_999;
        expect(counts(await svc.progress("h1", { refresh: true }))).toEqual([
          "/doc/a 1/2",
          "/doc/b 1/1",
        ]);
        expect(state.loads).toHaveLength(4);
        state.clock += 1;
        await svc.progress("h1", { refresh: true });
        expect(state.loads).toHaveLength(6);
      });
    });

    it("lets find and marks use a copy that progress has just refreshed", async () => {
      const { make, state } = setup({ texts: texts() });
      const svc = make();
      await svc.progress("h1");
      state.clock += 8 * 60_000;
      await svc.progress("h1", { refresh: true });
      state.clock += 5 * 60_000; // 13 minutes after the first load, 5 after the second
      await svc.find("h1", "one");
      await settle();
      expect(state.loads).toHaveLength(4);
    });
  });

  it("frees limiter slots as the window rolls, not all at once", async () => {
    const hubs = Object.fromEntries(Array.from({ length: 5 }, (_, i) => [`h${i}`, [`p${i}`]]));
    const { make, state } = setup({ hubs });
    const svc = make({ maxLoadsPerMinute: 2 });
    await svc.find("h0", "x"); // t = 0
    state.clock += 30_000;
    await svc.find("h1", "x"); // t = 30 s
    state.clock += 31_000; // t = 61 s: the first load has left the window, the second has not
    await svc.find("h2", "x");
    await expect(svc.find("h3", "x")).rejects.toThrow();
    expect(state.loads).toEqual(["p0", "p1", "p2"]);
  });
});
