"""
migrator.generators
-------------------
Code generators that emit Liferay artefacts from a Drupal source.

Currently exposes:

- :class:`~migrator.generators.site_initializer.SiteInitializerGenerator`
  — emits a Liferay Client Extension of type ``siteInitializer`` that
  pre-creates the Drupal schema (DDM Structures, Object Definitions,
  Picklists) before the data pipeline runs. See
  ``docs/site-initializer-architecture.md`` for the design contract.
"""

from .site_initializer import SiteInitializerGenerator, SiteInitializerGeneratorConfig

__all__ = ["SiteInitializerGenerator", "SiteInitializerGeneratorConfig"]
