import unittest
from unittest.mock import patch

import requests

from ai.checks import problems, unsupported_numbers
from ai.enhance import (
    AccountError, EditorAPI, brief_result, editor_result, filter_result, lay_out, origin, ranking_result,
)
from ai.enrich_news import headshot
from ai.materials import combine, discussion_text, find_discussion, html_text, paper_excerpt, writable
from daily_news.vendor_pages import parse_cards

ZH = {"title": "机器人开冰箱十次成了九次", "summary": "研究人员让机器人自己改动作代码。", "lede": "失败以后它会自己改代码。",
      "tags": ["人形机器人", "真机", "代码"], "analysis": ["机器人第一次把门又带上了，改了代码再来。"]}
EN = {"title": "A robot opened the fridge", "summary": "It rewrote its own motion code.", "lede": "It learns from failures.",
      "tags": ["humanoid", "hardware", "code"], "analysis": ["The arm swept the door shut, so it changed the program."]}


def rows(robots, ai, order="robotics"):
    groups = [("robotics", robots), ("ai_frontier", ai)]
    if order != "robotics":
        groups.reverse()
    return [{"id": f"{category}{i}", "category": category, "source": f"{category}{i}"}
            for category, count in groups for i in range(count)]


class LayoutTests(unittest.TestCase):
    def test_mix(self):
        for robots, ai, expected in [(10, 10, 4), (10, 2, 2), (2, 10, 6), (0, 10, 6)]:
            chosen = lay_out(rows(robots, ai), "news", 8, 3)
            self.assertEqual(sum(row["category"] == "ai_frontier" for row in chosen), expected)
            self.assertLessEqual(len(chosen), 8)

    def test_best_story_leads_but_one_lead_is_robotics(self):
        chosen = lay_out(rows(3, 5, order="ai"), "news", 8, 3)
        self.assertEqual([row["category"] for row in chosen[:3]], ["ai_frontier", "ai_frontier", "robotics"])

    def test_source_quota(self):
        same = [{"id": str(i), "category": "robotics", "source": "HN"} for i in range(6)]
        self.assertEqual(len(lay_out(same, "news", 8, 3, {"HN": 2})), 2)


class CheckTests(unittest.TestCase):
    def test_units_compare_equal(self):
        source = "More than 100,000 engineers, 600K episodes, $1.83 billion and a 0.47 success rate over 1,856 scenes"
        self.assertEqual(unsupported_numbers("10 万多名工程师，60 万个回合，18.3 亿美元，47%，约 1850 个场景", source), [])

    def test_flags_invented_numbers_only(self):
        self.assertEqual(unsupported_numbers("GPT-6.3 把成功率从 34.7% 提到 91%，12 月 22 日发布", "from 34.7% to 77.3%"), ["91"])

    def test_filler_is_reported(self):
        article = {"i18n": {"zh": {**ZH, "analysis": ["这标志着行业进入新阶段，材料未说明细节。"]}, "en": EN}}
        self.assertIn("标志着", problems(article, "")[0])


class DraftTests(unittest.TestCase):
    def test_papers_accept_story_layout(self):
        draft = {"i18n": {"zh": {**ZH, "debate": "", "caveat": "只试了十次。"}, "en": {**EN, "caveat": "Ten trials."}}}
        result = editor_result(draft, "papers")
        self.assertEqual(result["i18n"]["zh"]["caveat"], "只试了十次。")
        self.assertNotIn("debate", result)

    def test_bad_brief_does_not_sink_batch(self):
        good = {"id": "a", "zh": {k: ZH[k] for k in ("title", "summary", "tags")}, "en": {k: EN[k] for k in ("title", "summary", "tags")}}
        self.assertEqual(set(brief_result({"items": [good, {"id": "b", "zh": {}}, {"id": "x"}]}, {"a", "b"})), {"a"})

    def test_scores_use_ten_points(self):
        result = filter_result({"scores": [{"id": "a", "score": 9, "hook": "意外"}, {"id": "b", "score": 11}]}, {"a", "b"})
        self.assertEqual(result, {"a": {"score": 9, "hook": "意外"}})
        self.assertEqual(list(ranking_result({"ranking": [{"id": "b"}, {"id": "zz"}, {"id": "a", "why": "x"}]}, {"a", "b"})), ["b", "a"])


class MaterialTests(unittest.TestCase):
    def test_article_text_skips_chrome(self):
        page = ("<nav><p>Navigation text that is long enough to count</p></nav><article><p>The robot dropped the can on its first try.</p>"
                "<p>Subscribe to our newsletter for more stories like this</p></article>")
        self.assertEqual(html_text(page), "The robot dropped the can on its first try.")

    def test_excerpt_keeps_failures(self):
        filler = "The module encodes tokens for the policy network in a latent space. " * 900
        text = filler + "The policy fails when the door is mirrored, and each trial costs $5. " + filler
        self.assertIn("fails when the door is mirrored", paper_excerpt(text))

    def test_discussion_puts_busy_threads_first(self):
        story = {"children": [{"author": "quiet", "text": "ok", "children": []},
                              {"author": "busy", "text": "<p>Disagree</p>", "children": [{"author": "r", "text": "why", "children": []}]}]}
        self.assertTrue(discussion_text(story).startswith("[busy"))

    def test_lookup_requires_the_same_link(self):
        hits = {"hits": [{"objectID": "1", "url": "https://example.com/other", "num_comments": 90}]}
        with patch("ai.materials.api_json", return_value=hits):
            self.assertIsNone(find_discussion({"url": "https://example.com/story"}))

    def test_same_event_reports_are_combined(self):
        talk = {"site": "HN", "url": "u", "points": 9, "comments": 90, "text": "busy"}
        main = {"text": "Main report. " * 20, "basis": "full_text", "discussion": None}
        merged = combine(main, [("Other outlet", {"text": "Second angle. " * 20, "basis": "full_text", "discussion": talk})])
        self.assertIn("Second angle", merged["text"])
        self.assertEqual(merged["discussion"]["comments"], 90)

    def test_ranking_drops_absorbed_duplicates(self):
        ranking = ranking_result({"ranking": [{"id": "a", "merge": ["b", "zz"]}, {"id": "b", "merge": ["a"]}, {"id": "c"}]}, {"a", "b", "c"})
        self.assertEqual(list(ranking), ["a", "c"])
        self.assertEqual(ranking["a"]["merge"], ["b"])

    def test_chained_and_backward_merges_lose_nothing(self):
        chain = ranking_result({"ranking": [{"id": "a", "merge": ["b"]}, {"id": "b", "merge": ["c"]}, {"id": "c"}]}, {"a", "b", "c"})
        self.assertEqual({key: value["merge"] for key, value in chain.items()}, {"a": ["b", "c"]})
        backward = ranking_result({"ranking": [{"id": "a"}, {"id": "b", "merge": ["a", "c"]}]}, {"a", "b", "c"})
        self.assertEqual({key: value["merge"] for key, value in backward.items()}, {"a": ["b", "c"]})

    def test_empty_balance_stops_the_run(self):
        response = requests.Response()
        response.status_code = 402
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test", "API_DELAY_SECONDS": "0"}):
            api = EditorAPI()
        with patch.object(api.session, "post", return_value=response) as post, self.assertRaises(AccountError):
            api.ask("m", "p", {}, dict, "papers ranking")
        self.assertEqual(post.call_count, 1)

    def test_reporter_portrait_is_not_an_illustration(self):
        self.assertTrue(headshot("Dominic Preston", 800, 800))
        self.assertFalse(headshot("Jensen Huang", 1200, 675))
        self.assertFalse(headshot("A robot arm sorts parcels", 800, 800))

    def test_bare_headline_is_not_writable(self):
        self.assertFalse(writable({"text": "", "discussion": None}))

    def test_origin_names_publisher(self):
        self.assertEqual(origin({"source": "Hacker News", "url": "https://www.blog.google/x"}), "blog.google")


class VendorPageTests(unittest.TestCase):
    def test_dated_card(self):
        html = """<article><header><a href="/news/policy">Policy updates</a>
        <time>Dec 21, 2026</time></header><a href="/news/model"><h2>Model release</h2></a></article>"""
        entry, = parse_cards(html, "https://www.anthropic.com/news")
        self.assertEqual(entry["title"], "Model release")
        self.assertEqual(entry["published_parsed"][:3], (2026, 12, 21))


if __name__ == "__main__":
    unittest.main()
