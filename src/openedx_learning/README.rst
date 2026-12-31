Learning App
============

The ``openedx_learning`` app holds models and APIs for what learners are meant to achieve
and how they get there. Its sibling ``openedx_content`` holds the material itself.

Like ``openedx_content``, it is one Django app split into applets. Its first applet is
``cbe``, for Competency-Based Education; Learning Pathways are expected to follow.

In the layering that ``.importlinter`` enforces, this app sits above ``openedx_catalog``,
``openedx_content`` and ``openedx_tagging``. It may build on any of them; none may import it.

Setting up a consuming project
------------------------------

A project that uses this app's REST API needs three things in place. Its URLconf includes
``openedx_learning.urls`` under whatever prefix it likes, and the CBE API is then served under
``<prefix>cbe/v1/``. Its ``INSTALLED_APPS`` lists ``rules.apps.AutodiscoverRulesConfig``, not
plain ``rules``, because only the autodiscovering config imports each app's ``rules.py`` and so
registers the permissions declared there. Its ``AUTHENTICATION_BACKENDS`` includes
``rules.permissions.ObjectPermissionBackend``, the backend that answers ``has_perm`` from those
registered permissions. If either ``rules`` setting is missing, the API answers 403 to every
caller who is not a superuser, and nothing in the logs says why. Superusers pass every
``has_perm`` check regardless, so testing as one hides the problem.

A host that serves learners, such as the LMS, also includes ``openedx_learning.learner_urls``,
which serves the learner routes under ``<prefix>cbe/v1/``. A host that serves only learners
includes it instead of ``openedx_learning.urls``. The learner permission
``openedx_learning.view_course_competency_criteria`` admits any signed-in user by default, so a
host must override it with ``rules.set_perm`` before exposing the route, for example to admit
only learners with an active enrollment and course staff. The response lists the
usage keys of every subsection with criteria, including hidden and unreleased ones.

.. code-block:: python

    # settings
    INSTALLED_APPS = [
        ...,
        "rules.apps.AutodiscoverRulesConfig",
        "openedx_learning",
    ]
    AUTHENTICATION_BACKENDS = [
        ...,
        "rules.permissions.ObjectPermissionBackend",
    ]

    # urls.py: serves the CBE API under api/cbe/v1/
    urlpatterns = [
        path("api/", include("openedx_learning.urls")),
        path("api/", include("openedx_learning.learner_urls")),
    ]

The learner routes that name a learner with a ``learner_id`` query parameter ask a resolver whose
data the request may read. The built-in default admits only the requester: a request with no
``learner_id``, or with the requester's own id, reads the requester's data, and any other id answers
404. A host that lets course staff read another learner's data, or supports masquerading, registers
its own callable with ``set_learner_resolver`` at startup:

.. code-block:: python

    # apps.py of one of the host's apps
    from django.apps import AppConfig


    class MyHostConfig(AppConfig):
        name = "my_host_app"

        def ready(self):
            from openedx_learning.applets.cbe.rest_api.learner_resolver import set_learner_resolver

            from .resolvers import learner_resolver

            set_learner_resolver(learner_resolver)

The callable's contract is in
`ADR 0008 <../../docs/openedx_learning/decisions/0008-learner-resolver.rst>`__.
