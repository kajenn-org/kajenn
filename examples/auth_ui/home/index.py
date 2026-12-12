"""The public home page of the demo site."""

from gramlot import Page as BasePage


class Page(BasePage):
    title = "Kajenn authentication demo"

    def main(self, root):
        pane = root.main(class_="example-page stack")
        pane.h1("Kajenn authentication demo")
        links = pane.ul()
        links.li().a("Warehouse (protected page)", href="/warehouse/", id="home-warehouse")
        links.li().a("Administration of users, groups, tags and tokens", href="/_auth/ui/",
                     id="home-admin")
        links.li().a("Sign in", href="/_auth/ui/login?next=/", id="home-login")
