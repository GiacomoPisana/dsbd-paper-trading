"""Microservice chassis: the cross-cutting concerns every service of the platform needs.

Each service depends on this package instead of re-implementing logging, request ids,
resilient remote calls, authentication and health checks on its own.
"""
