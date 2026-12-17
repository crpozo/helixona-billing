"""The tab bar (2026-12-17): ten bots did not fit in one row. "All bots"
lists every bot; the bar holds the ones that are open; a tab can be closed
without anything happening to its bot. And the page is white.

The behaviour was checked in a browser when it was written (open, close,
reload, a link, ten tabs at three widths, the keys); these hold the pieces
it stands on.
"""
import os
import re
import unittest

os.environ.setdefault('AWS_ACCESS_KEY_ID', 'test')
os.environ.setdefault('AWS_SECRET_ACCESS_KEY', 'test')
os.environ.setdefault('SQS_QUEUE_URL', 'https://sqs.test/q')

import dashboard

H = dashboard.DASHBOARD_HTML


def fn(name):
    i = H.index('function ' + name + '(')
    j = H.index('\n        }\n', i)
    return H[i:j]


class TheMenuOfAllBots(unittest.TestCase):
    def test_every_bot_is_in_a_group(self):
        groups = re.search(r'const TAB_GROUPS = (\[\[.*?\]\]\]);', H, re.S).group(1)
        listed = re.findall(r"'([a-z]+)'", groups.replace("'Claims'", '').replace("'Payments'", '').replace("'Patients'", '').replace("'Encounters', [", '['))
        self.assertEqual(sorted(listed), sorted(dashboard.BOT_ROUTING), 'a bot left out of the groups would fall under "Other"')
        for area in ('Claims', 'Payments', 'Patients', 'Encounters'):
            self.assertIn(f"['{area}', [", groups)
        self.assertIn("rest.length ? [['Other', rest]] : []", H, 'and one added later still shows')

    def test_the_button_the_search_and_the_marks(self):
        self.assertIn('id="allbots-btn" type="button" aria-haspopup="true" aria-expanded="false"', H)
        self.assertIn('<input type="search" id="allbots-search"', H)
        line = fn('botLine')
        self.assertIn('data-open-bot="', line)
        self.assertIn("(open ? '<span class=\"op\">open</span>' : '')", line)
        self.assertIn("'<span class=\"st-dot ' + st[0]", line)
        status = fn('statusOf')
        self.assertIn("return ['running', 'Running'];", status)
        self.assertIn("return ['bad', 'Finished with errors'];", status)
        self.assertIn(".st-dot.running{background:var(--success)}", H, 'running is green, errors amber, idle grey')
        self.assertIn(".st-dot.bad{background:#f59e0b}", H)
        self.assertIn('id="tab-add" type="button" aria-label="Open a bot"', H, 'the + opens the same menu')
        self.assertIn('onclick="toggleAllBots()">+</button>', H)

    def test_a_bot_that_is_not_open_is_counted_not_opened(self):
        count = fn('updateAllBotsCount')
        self.assertIn("allBots().filter(b => !tabsState.open.includes(b) && statusOf(b)[0]).length", count)
        self.assertNotIn('setActiveBot', count)
        self.assertNotIn('openTab', count)


class OpeningAndClosing(unittest.TestCase):
    def test_closing_takes_the_tab_off_the_bar_and_nothing_else(self):
        close = fn('closeTab')
        for word in ('fetch(', 'stop', 'postTask', '/api/'):
            self.assertNotIn(word, close)
        self.assertIn("const next = tabsState.open[i] || tabsState.open[i - 1] || '';", close, 'the tab beside it becomes the active one')
        self.assertIn('if (next) setActiveBot(next); else showHome();', close)
        self.assertIn("aria-label=\"Close ' + name + '\"", H)
        self.assertIn('title="Close this tab (the bot keeps running)"', H)

    def test_with_none_open_the_view_of_all_bots(self):
        self.assertIn("document.body.setAttribute('data-home', '1');", fn('showHome'))
        self.assertIn('body[data-home] .shell > :not(.tb):not(.tabbar):not(#allbots-home){display:none !important}', H)
        home = fn('renderHome')
        self.assertIn('class="bot-card" type="button" data-open-bot="', home)
        self.assertIn("runHeadline(s) + ' · ' + runSub(s)", home, 'its last run')

    def test_what_is_open_is_remembered(self):
        self.assertIn("const TABS_KEY = 'hx_tabs', TABS_DEFAULT = ['submissions', 'denials', 'claimlogs'];", H)
        self.assertIn("localStorage.setItem(TABS_KEY, JSON.stringify(tabsState))", H)
        load = fn('loadTabs')
        self.assertIn("st.open = st.open.filter((b, i, a) => b in BOT_NOVNC && a.indexOf(b) === i);", load, 'a bot that is gone is dropped')
        active = fn('setActiveBot')
        self.assertIn('if (!tabsState.open.includes(bot)) tabsState.open.push(bot);', active)
        self.assertIn('saveTabs();', active)

    def test_every_tab_has_its_address(self):
        self.assertIn('setHash(bot);', fn('setActiveBot'))
        self.assertIn("if (h in BOT_NOVNC) return h;", fn('botFromHash'))
        self.assertIn("const want = botFromHash() || tabsState.active || tabsState.open[0] || '';", H, 'a link to a bot that was not open opens it')
        self.assertIn("window.addEventListener('hashchange'", H)


class OneRowAlways(unittest.TestCase):
    def test_they_shrink_and_then_go_to_the_menu(self):
        self.assertIn('.tabbar .subtabs{flex:0 1 auto;min-width:0;overflow:hidden;', H)
        self.assertIn('flex-wrap:nowrap', H)
        self.assertIn('.tabbar .subtab{flex:0 1 auto;min-width:150px;max-width:250px;', H)
        self.assertIn('text-overflow:ellipsis', H)
        layout = fn('layoutTabs')
        self.assertIn('bar.scrollWidth > bar.clientWidth + 1', layout)
        self.assertIn("const cand = shown().filter(t => t.dataset.bot !== active).pop();", layout, 'the last ones go, never the active one')
        self.assertIn('if (more) more.hidden = !over.length;', layout)
        self.assertIn('id="tab-more" type="button" aria-haspopup="true"', H)
        self.assertNotIn('overflow-x:auto', H.split('.tabbar{', 1)[1].split('.run-dot{', 1)[0], 'no sideways scroll in the bar')

    def test_on_a_phone_only_the_active_tab(self):
        layout = fn('layoutTabs')
        self.assertIn("window.matchMedia('(max-width: 700px)').matches", layout)
        self.assertIn("if (narrow) { for (const t of shown()) if (t.dataset.bot !== active) { t.classList.add('over'); over.push(t.dataset.bot); } }", layout)


class ForEveryone(unittest.TestCase):
    def test_roles_and_keys(self):
        self.assertIn('id="bot-tabs" role="tablist"', H)
        layout = fn('layoutTabs')
        self.assertIn("t.setAttribute('role', 'tab'); t.setAttribute('aria-selected', on ? 'true' : 'false'); t.tabIndex = on ? 0 : -1;", layout)
        self.assertIn("if (ev.key === 'ArrowRight' || ev.key === 'ArrowLeft')", H)
        self.assertIn("else if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); setActiveBot(tab.dataset.bot);", H)
        self.assertNotIn("ev.ctrlKey && ev.key === 'w'", H, 'Ctrl+W is the browser\'s')

    def test_the_area_over_the_title(self):
        self.assertIn('<div class="page-area" id="page-area"></div>', H)
        self.assertIn("set('page-area', 'Bots / ' + areaOf(bot));", H)

    def test_the_tabs_themselves_are_the_ones_the_rest_of_the_page_knows(self):
        # Each bot still has its .subtab with data-bot: the run dots, the
        # task menu and the view-only page are built on them.
        for bot in dashboard.BOT_ROUTING:
            self.assertIn(f'<div class="subtab{" on" if bot == "submissions" else ""}" data-bot="{bot}" onclick="setActiveBot(\'{bot}\')">', H)


class White(unittest.TestCase):
    def test_the_page(self):
        self.assertIn('--bg:#ffffff;--bg2:#ffffff;--panel:#ffffff;', H)
        self.assertIn('--bdr:#e8e8e8;', H)
        light = H.split(':root{', 1)[1].split('}', 1)[0]
        for cream in ('#fdfcfa', '#faf8f4', '#f6f3ee', '#e8e3da', '#d6cfc3'):
            self.assertNotIn(cream, light)
            self.assertNotIn(cream, H.lower().split('data-theme="dark"', 1)[0])
        self.assertIn('--accent:#9a7836;', light, 'the gold stays')

    def test_the_pin_page(self):
        page = dashboard.PIN_PAGE
        self.assertIn('background:#ffffff;color:#1d1b18', page)
        self.assertNotIn('#0d1117', page)
        self.assertIn("if (ev.key === 'Enter' || ev.keyCode === 13) {", page, 'Enter still sends the PIN')


class TheRunDrawerOpensOnlyFromItsButton(unittest.TestCase):
    def test_closed_on_every_showing_of_the_page_and_not_there_when_closed(self):
        import dashboard
        h = dashboard.DASHBOARD_HTML
        self.assertIn("window.addEventListener('pageshow', () => toggleRail(false));", h)
        self.assertIn("document.addEventListener('DOMContentLoaded', () => toggleRail(false));", h)
        self.assertEqual(h.count('toggleRail(true)'), 1, 'one thing opens it: the Run & log button')
        self.assertIn('onclick="toggleRail(true)">Run &amp; log</button>', h)
        closed = h.split('.main > .task-panel{position:fixed', 1)[1].split('}', 1)[0]
        self.assertIn('visibility:hidden', closed)
        self.assertIn('body.rail-open .main > .task-panel{transform:none;visibility:visible', h)
        self.assertNotIn("classList.add('rail-open')", h)

if __name__ == '__main__':
    unittest.main()
