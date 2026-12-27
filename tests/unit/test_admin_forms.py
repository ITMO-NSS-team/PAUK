import unittest

from tests.unit.admin_forms import RenderedForms, form_data


class RenderedFormsTest(unittest.TestCase):
    def test_submitted_values_are_not_always_editable(self):
        form = RenderedForms("""
            <form method="post">
              <input type="hidden" name="csrf" value="token">
              <input readonly name="name" value="Original">
              <fieldset disabled><input name="email"></fieldset>
              <select disabled name="triple"><option value="edge">Edge</option></select>
              <button>Save</button>
            </form>
        """).with_button("Save")
        self.assertEqual(form["fields"], {"csrf": "token", "name": "Original"})
        for name in ("csrf", "name", "email", "triple"):
            with self.subTest(name=name), self.assertRaises(AssertionError):
                form_data(form, **{name: "edge"})

    def test_only_enabled_choices_of_the_requested_form_can_be_selected(self):
        form = RenderedForms("""
            <input form="other" type="radio" name="chosen" value="A1">
            <input form="answer" type="radio" name="chosen" value="A2">
            <form id="answer" method="post">
              <select name="triple">
                <option selected disabled value="">Choose</option>
                <option disabled value="old">Old</option>
                <option value="new">New</option>
              </select>
              <button>Save</button>
            </form>
        """).with_button("Save")
        self.assertEqual(form["fields"], {})
        self.assertEqual(form_data(form, triple="new", chosen="A2"), {"triple": "new", "chosen": "A2"})
        for change in ({"triple": "old"}, {"chosen": "A1"}):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                form_data(form, **change)
