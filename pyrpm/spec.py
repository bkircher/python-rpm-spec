"""Python module for parsing RPM spec files.

This module allows to parse RPM spec files and gives simple access to various bits of information contained in the spec file.

"""

from __future__ import annotations

import os
import re
import sys
from warnings import warn
from abc import ABCMeta, abstractmethod
from typing import TYPE_CHECKING, Any, Callable, ClassVar, NamedTuple, TypeVar, cast

if TYPE_CHECKING:
    from typing_extensions import override
elif sys.version_info >= (3, 12):
    from typing import override
else:
    try:
        from typing_extensions import override
    except ImportError:
        F = TypeVar("F", bound=Callable[..., Any])

        def override(func: F, /) -> F:
            return func


__all__: list[str] = ["Spec", "replace_macros", "Package", "warnings_enabled"]


# Set this to True if you want the library to issue warnings during parsing.
warnings_enabled: bool = False


class _Tag(metaclass=ABCMeta):
    name: str
    pattern_obj: re.Pattern[str]
    attr_type: type[Any]

    def __init__(self, name: str, pattern_obj: re.Pattern[str], attr_type: type[Any]) -> None:
        self.name = name
        self.pattern_obj = pattern_obj
        self.attr_type = attr_type

    def test(self, line: str) -> re.Match[str] | None:
        return re.search(self.pattern_obj, line)

    def update(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple["Spec", dict[str, Any]]:
        """Update given spec object and parse context and return them again.

        :param spec_obj: An instance of Spec class
        :param context: The parse context
        :param match_obj: The re.match object
        :param line: The original line
        :return: Given updated Spec instance and parse context dictionary.
        """

        assert spec_obj
        assert context
        assert match_obj
        assert line

        return self.update_impl(spec_obj, context, match_obj, line)

    @abstractmethod
    def update_impl(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple[Spec, dict[str, Any]]:
        pass

    @staticmethod
    def current_target(spec_obj: Spec, context: dict[str, Any]) -> Spec | Package:
        target_obj: Spec | Package = spec_obj
        current_subpackage = context.get("current_subpackage")
        if isinstance(current_subpackage, Package):
            target_obj = current_subpackage
        return target_obj


class _MultilineSection(NamedTuple):
    target: Spec | Package
    field: str


class _NameValue(_Tag):
    """Parse a simple name → value tag."""

    def __init__(self, name: str, pattern_obj: re.Pattern[str], attr_type: type[Any] | None = None) -> None:
        super().__init__(name, pattern_obj, cast(type[Any], attr_type if attr_type else str))

    @override
    def update_impl(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple[Spec, dict[str, Any]]:
        if self.name == "changelog":
            context["current_subpackage"] = None
            context["multiline"] = _MultilineSection(spec_obj, "changelog")
            return spec_obj, context

        target_obj: Spec | Package = _Tag.current_target(spec_obj, context)
        value = match_obj.group(1)

        # Sub-packages
        if self.name == "name":
            spec_obj.packages = []
            spec_obj.packages.append(Package(value))

        setattr(target_obj, self.name, self.attr_type(value))
        return spec_obj, context


class _Description(_Tag):
    """Select the target of a %description section."""

    @override
    def update_impl(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple[Spec, dict[str, Any]]:
        target = self._target(spec_obj, match_obj.group(1))
        if target is not None:
            context["multiline"] = _MultilineSection(target, "description")
        return spec_obj, context

    @staticmethod
    def _target(spec_obj: Spec, arguments: str) -> Spec | Package | None:
        name = None
        full_name = False
        options = iter(arguments.split())
        for option in options:
            if option == "-n":
                full_name = True
            elif option == "-l":
                # Each package has one description field for the default language.
                if next(options, None) != "C":
                    return None
            elif option.startswith("-") or name is not None:
                return None
            else:
                name = option

        if name is None:
            return None if full_name else spec_obj
        if full_name and name == spec_obj.name:
            return spec_obj
        package_name = name if full_name else f"{spec_obj.name}-{name}"
        return next((package for package in reversed(spec_obj.packages) if package.name == package_name), None)


class _MacroDef(_Tag):
    """Parse global macro definitions."""

    def __init__(self, name: str, pattern_obj: re.Pattern[str]) -> None:
        super().__init__(name, pattern_obj, str)

    @override
    def update_impl(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple[Spec, dict[str, Any]]:
        name, value = match_obj.groups()
        raw_value = value.rstrip()
        stored_value = raw_value
        if _macro_references_itself(raw_value, name):
            try:
                stored_value = replace_macros(raw_value, spec_obj)
            except RuntimeError:
                stored_value = raw_value
        spec_obj.macros[name] = stored_value
        if name not in _tag_names:
            # Also make available as attribute of spec object
            setattr(spec_obj, name, stored_value)
        return spec_obj, context


def _macro_references_itself(raw_value: str, macro_name: str) -> bool:
    """Check if a macro definition references itself."""
    brace_pattern = rf"(?<!%)%{{{re.escape(macro_name)}}}"
    bare_pattern = rf"(?<!%)%{re.escape(macro_name)}\b"
    return bool(re.search(brace_pattern, raw_value) or re.search(bare_pattern, raw_value))


def _braced_macro_ends(value: str) -> dict[int, int]:
    """Map each braced macro's start to the index after its closing brace."""
    ends: dict[int, int] = {}
    if "%{" not in value:
        return ends

    openings: list[int] = []
    for index, char in enumerate(value):
        if char == "{":
            openings.append(index)
        elif char == "}" and openings:
            opening = openings.pop()
            if opening > 0 and value[opening - 1] == "%":
                ends[opening - 1] = index + 1
        elif char in "\r\n":
            openings.clear()
    return ends


def _tokenize_dependencies(value: str) -> list[str]:
    """Split a dependency list and keep Boolean expressions and braced macros intact."""
    tokens: list[str] = []
    macro_ends = _braced_macro_ends(value)
    start = index = depth = 0

    while index < len(value):
        char = value[index]
        if char == "%" and (macro_end := macro_ends.get(index)) is not None:
            index = macro_end
            continue
        if char == "(" and (index == start or depth > 0):
            depth += 1
        elif char == ")" and depth > 0:
            depth -= 1
        elif not depth and char in "\t\n, ":
            if index > start:
                tokens.append(value[start:index])
            start = index + 1
        index += 1

    tail = value[start:]
    if depth > 0:
        # Keep the ordinary split if a Boolean expression is incomplete.
        tokens.extend(token for token in re.split("[\t\n, ]", tail) if token)
    elif tail:
        tokens.append(tail)
    return tokens


_dependency_tag_names = {
    "build_requires",
    "requires",
    "conflicts",
    "obsoletes",
    "provides",
    "recommends",
    "suggests",
    "supplements",
    "enhances",
}


class _List(_Tag):
    """Parse a tag that expands to a list."""

    def __init__(self, name: str, pattern_obj: re.Pattern[str]) -> None:
        super().__init__(name, pattern_obj, list)

    @override
    def update_impl(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple[Spec, dict[str, Any]]:
        target_obj: Spec | Package = _Tag.current_target(spec_obj, context)

        if not hasattr(target_obj, self.name):
            setattr(target_obj, self.name, [])

        value = match_obj.group(1)
        if self.name == "packages":
            if value == "-n":
                subpackage_name = re.split(r"\s+", line)[-1].rstrip()
            else:
                subpackage_name = f"{spec_obj.name}-{value}"
            package = Package(subpackage_name)
            context["current_subpackage"] = package
            context["in_package_header"] = True
            package.is_subpackage = True
            spec_obj.packages.append(package)
            return spec_obj, context
        if self.name in _dependency_tag_names:
            # Remove comments on same line
            value = value.split("#", 2)[0].rstrip()

            # It's also legal to do:
            #   Requires: a b c
            #   Requires: b >= 3.1
            #   Requires: a, b >= 3.1, c

            # Join a comparison operator and version to the dependency name.
            values: list[str] = []
            add = False
            for val in _tokenize_dependencies(value):
                if add:
                    add = False
                    val = values.pop() + " " + val
                elif val in [">=", "!=", ">", "<", "<=", "==", "="]:
                    add = True  # Add next value to this one
                    val = values.pop() + " " + val
                values.append(val)

            for val in values:
                requirement = Requirement(val)
                cast("list[Requirement]", getattr(target_obj, self.name)).append(requirement)
            return spec_obj, context
        target_list = cast("list[str]", getattr(target_obj, self.name))
        target_list.append(value)

        return spec_obj, context


class _ListAndDict(_Tag):
    """Parse a tag that expands to a list and to a dict."""

    def __init__(self, name: str, pattern_obj: re.Pattern[str]) -> None:
        super().__init__(name, pattern_obj, list)

    @override
    def update_impl(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple[Spec, dict[str, Any]]:
        source_name, value = match_obj.groups()
        spec_dictionary = cast("dict[str, str]", getattr(spec_obj, f"{self.name}_dict"))
        spec_dictionary[source_name] = value
        target_obj: Spec | Package = _Tag.current_target(spec_obj, context)
        # If we are in a subpackage, add sources and patches to the subpackage dicts as well
        if isinstance(target_obj, Package) and target_obj.is_subpackage:
            package_dictionary = cast("dict[str, str]", getattr(target_obj, f"{self.name}_dict"))
            package_dictionary[source_name] = value
            cast("list[str]", getattr(target_obj, self.name)).append(value)
        cast("list[str]", getattr(spec_obj, self.name)).append(value)
        return spec_obj, context


class _SplitValue(_NameValue):
    """Parse a (name->value) tag, and at the same time split the tag to a list."""

    name_list: str
    sep: str | None

    def __init__(self, name: str, pattern_obj: re.Pattern[str], sep: str | None = None) -> None:
        super().__init__(name, pattern_obj)
        self.name_list = f"{name}_list"
        self.sep = sep

    @override
    def update_impl(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple[Spec, dict[str, Any]]:
        spec_obj, context = super().update_impl(spec_obj, context, match_obj, line)

        target_obj: Spec | Package = _Tag.current_target(spec_obj, context)
        value = cast(str, getattr(target_obj, self.name))
        values = value.split(self.sep)
        setattr(target_obj, self.name_list, values)

        return spec_obj, context


def re_tag_compile(tag: str) -> re.Pattern[str]:
    return re.compile(tag, re.IGNORECASE)


class _DummyMacroDef(_Tag):
    """Parse global macro definitions."""

    def __init__(self, name: str, pattern_obj: re.Pattern[str]) -> None:
        super().__init__(name, pattern_obj, str)

    @override
    def update_impl(
        self, spec_obj: Spec, context: dict[str, Any], match_obj: re.Match[str], line: str
    ) -> tuple[Spec, dict[str, Any]]:
        del match_obj
        context["line_processor"] = None
        if warnings_enabled:
            warn("Unknown macro: " + line)
        return spec_obj, context


_tags = [
    _NameValue("name", re_tag_compile(r"^Name\s*:\s*(\S+)")),
    _NameValue("version", re_tag_compile(r"^Version\s*:\s*(\S+)")),
    _NameValue("epoch", re_tag_compile(r"^Epoch\s*:\s*(\S+)")),
    _NameValue("release", re_tag_compile(r"^Release\s*:\s*(\S+)")),
    _NameValue("summary", re_tag_compile(r"^Summary\s*:\s*(.+)")),
    _Description("description", re_tag_compile(r"^%description(?=\s|$)\s*(.*)"), str),
    _NameValue("changelog", re_tag_compile(r"^%changelog\s*(\S*)")),
    _NameValue("license", re_tag_compile(r"^License\s*:\s*(.+)")),
    _NameValue("group", re_tag_compile(r"^Group\s*:\s*(.+)")),
    _NameValue("url", re_tag_compile(r"^URL\s*:\s*(\S+)")),
    _NameValue("buildroot", re_tag_compile(r"^BuildRoot\s*:\s*(\S+)")),
    _SplitValue("buildarch", re_tag_compile(r"^BuildArch\s*:\s*(\S+)")),
    _SplitValue("excludearch", re_tag_compile(r"^ExcludeArch\s*:\s*(.+)")),
    _SplitValue("exclusivearch", re_tag_compile(r"^ExclusiveArch\s*:\s*(.+)")),
    _ListAndDict("sources", re_tag_compile(r"^(Source\d*\s*):\s*(.+)")),
    _ListAndDict("patches", re_tag_compile(r"^(Patch\d*\s*):\s*(\S+)")),
    _List("build_requires", re_tag_compile(r"^BuildRequires\s*:\s*(.+)")),
    _List("requires", re_tag_compile(r"^Requires\s*:\s*(.+)")),
    _List("conflicts", re_tag_compile(r"^Conflicts\s*:\s*(.+)")),
    _List("obsoletes", re_tag_compile(r"^Obsoletes\s*:\s*(.+)")),
    _List("provides", re_tag_compile(r"^Provides\s*:\s*(.+)")),
    _List("recommends", re_tag_compile(r"^Recommends\s*:\s*(.+)")),
    _List("suggests", re_tag_compile(r"^Suggests\s*:\s*(.+)")),
    _List("supplements", re_tag_compile(r"^Supplements\s*:\s*(.+)")),
    _List("enhances", re_tag_compile(r"^Enhances\s*:\s*(.+)")),
    _List("packages", re_tag_compile(r"^%package\s+(\S+)")),
    _MacroDef("define", re_tag_compile(r"^%define\s+(\S+)\s+(\S.*)")),
    _MacroDef("global", re_tag_compile(r"^%global\s+(\S+)\s+(\S.*)")),
    _DummyMacroDef("dummy", re_tag_compile(r"^%[a-z_]+\b.*$")),
]

_tag_names = [tag.name for tag in _tags]

_macro_pattern = re.compile(r"%(?:\{|\w+\b)")


# Only section directives close a package header. Conditionals and macros do not.
_body_section_pattern = re_tag_compile(r"""(?x)^%(?:
    description | changelog | prep | generate_buildrequires | conf | build | install | check | clean | files
    | pre | post | preun | postun | pretrans | posttrans | preuntrans | postuntrans | verifyscript
    | trigger(?:prein | in | un | postun) | (?:trans)?filetrigger(?:in | un | postun)
    | sourcelist | patchlist | sepolicy
)(?=\s|$)""")


def _parse(spec_obj: Spec, context: dict[str, Any], line: str) -> tuple[Spec, dict[str, Any]]:
    if _body_section_pattern.match(line):
        context["in_package_header"] = False

    for tag in _tags:
        match = tag.test(line)
        if match:
            if tag.name in _dependency_tag_names and context.get("in_package_header") is False:
                continue
            context.pop("multiline", None)
            return tag.update(spec_obj, context, match, line)
    multiline = context.get("multiline")
    if isinstance(multiline, _MultilineSection):
        target, field = multiline
        previous_text = getattr(target, field, "") or ""
        setattr(target, field, str(previous_text) + line + os.linesep)

    return spec_obj, context


class Requirement:
    """Represents a single requirement or build requirement in an RPM spec file.

    Each spec file contains one or more requirements or build requirements.
    For example, consider following spec file::

        Name:           foo
        Version:        0.1

        %description
        %{name} is the library that everyone needs.

        %package devel
        Summary: Header files, libraries and development documentation for %{name}
        Group: Development/Libraries
        Requires: %{name}%{?_isa} = %{version}-%{release}
        BuildRequires: gstreamer%{?_isa} >= 0.1.0

        %description devel
        This package contains the header files, static libraries, and development
        documentation for %{name}. If you like to develop programs using %{name}, you
        will need to install %{name}-devel.

    This spec file's requirements have a name and either a required or minimum
    version. For a Boolean dependency or a standalone braced macro, ``line``
    and ``name`` contain the full text, and ``operator`` and ``version`` are ``None``.
    """

    expr: ClassVar[re.Pattern[str]] = re.compile(r"(.*?)\s+([<>]=?|=)\s+(\S+)")

    def __init__(self, name: str) -> None:
        assert isinstance(name, str)
        self.line: str = name
        self.name: str
        self.operator: str | None
        self.version: str | None
        is_boolean = name.startswith("(") and name.endswith(")")
        is_braced_macro = name.startswith("%{") and _braced_macro_ends(name).get(0) == len(name)
        match = None if is_boolean or is_braced_macro else Requirement.expr.match(name)
        if match:
            self.name = match.group(1)
            self.operator = match.group(2)
            self.version = match.group(3)
        else:
            self.name = name
            self.operator = None
            self.version = None

    @override
    def __eq__(self, o: object) -> bool:
        if isinstance(o, str):
            return self.line == o
        if isinstance(o, Requirement):
            return self.name == o.name and self.operator == o.operator and self.version == o.version
        return False

    @override
    def __repr__(self) -> str:
        return f"Requirement('{self.line}')"


class Package:
    """Represents a single package in a RPM spec file.

    Each spec file describes at least one package and can contain one or more subpackages (described
    by the %package directive). For example, consider following spec file::

        Name:           foo
        Version:        0.1

        %description
        %{name} is the library that everyone needs.

        %package devel
        Summary: Header files, libraries and development documentation for %{name}
        Group: Development/Libraries
        Requires: %{name}%{?_isa} = %{version}-%{release}

        %description devel
        This package contains the header files, static libraries, and development
        documentation for %{name}. If you like to develop programs using %{name}, you
        will need to install %{name}-devel.

        %package -n bar
        Summary: A command line client for foo.
        License: GPLv2+

        %description -n bar
        This package contains a command line client for foo.

    This spec file will create three packages:

    * A package named foo, the base package.
    * A package named foo-devel, a subpackage.
    * A package named bar, also a subpackage, but without the foo- prefix.

    As you can see above, the name of a subpackage normally includes the main package name. When the
    -n option is added to the %package directive, the prefix of the base package name is omitted and
    a completely new name is used.

    """

    # pylint: disable=too-many-instance-attributes
    name: str
    summary: str | None
    description: str | None
    changelog: str | None
    license: str | None
    group: str | None
    url: str | None
    buildroot: str | None
    epoch: str | None
    release: str | None
    version: str | None
    buildarch: str | None
    buildarch_list: list[str]
    excludearch: str | None
    excludearch_list: list[str]
    exclusivearch: str | None
    exclusivearch_list: list[str]
    sources: list[str]
    sources_dict: dict[str, str]
    patches: list[str]
    patches_dict: dict[str, str]
    build_requires: list["Requirement"]
    requires: list["Requirement"]
    conflicts: list["Requirement"]
    obsoletes: list["Requirement"]
    provides: list["Requirement"]
    recommends: list["Requirement"]
    suggests: list["Requirement"]
    supplements: list["Requirement"]
    enhances: list["Requirement"]
    is_subpackage: bool

    def __init__(self, name: str) -> None:
        assert isinstance(name, str)

        for tag in _tags:
            if tag.attr_type is list:
                if tag.name == "packages":
                    continue
                setattr(self, tag.name, tag.attr_type())
            else:
                setattr(self, tag.name, None)

        self.summary = None
        self.description = None
        self.changelog = None
        self.license = None
        self.group = None
        self.url = None
        self.buildroot = None
        self.version = None
        self.epoch = None
        self.release = None
        self.buildarch = None
        self.excludearch = None
        self.exclusivearch = None
        self.buildarch_list = []
        self.excludearch_list = []
        self.exclusivearch_list = []
        self.sources = []
        self.sources_dict = {}
        self.patches = []
        self.patches_dict = {}
        self.build_requires = []
        self.requires = []
        self.conflicts = []
        self.obsoletes = []
        self.provides = []
        self.recommends = []
        self.suggests = []
        self.supplements = []
        self.enhances = []
        self.name = name
        self.is_subpackage = False

    @override
    def __repr__(self) -> str:
        return f"Package('{self.name}')"


class Spec:
    """Represents a single spec file."""

    # pylint: disable=too-many-instance-attributes
    name: str | None
    version: str | None
    epoch: str | None
    release: str | None
    summary: str | None
    description: str | None
    changelog: str | None
    license: str | None
    group: str | None
    url: str | None
    buildroot: str | None
    buildarch: str | None
    buildarch_list: list[str]
    excludearch: str | None
    excludearch_list: list[str]
    exclusivearch: str | None
    exclusivearch_list: list[str]
    sources: list[str]
    sources_dict: dict[str, str]
    patches: list[str]
    patches_dict: dict[str, str]
    build_requires: list["Requirement"]
    requires: list["Requirement"]
    conflicts: list["Requirement"]
    obsoletes: list["Requirement"]
    provides: list["Requirement"]
    recommends: list["Requirement"]
    suggests: list["Requirement"]
    supplements: list["Requirement"]
    enhances: list["Requirement"]
    packages: list["Package"]
    macros: dict[str, str]

    def __init__(self) -> None:
        for tag in _tags:
            if tag.attr_type is list:
                setattr(self, tag.name, tag.attr_type())
            else:
                setattr(self, tag.name, None)

        self.name = None
        self.version = None
        self.epoch = None
        self.release = None
        self.summary = None
        self.description = None
        self.changelog = None
        self.license = None
        self.group = None
        self.url = None
        self.buildroot = None
        self.buildarch = None
        self.excludearch = None
        self.exclusivearch = None
        self.buildarch_list = []
        self.excludearch_list = []
        self.exclusivearch_list = []
        self.sources = []
        self.sources_dict = {}
        self.patches = []
        self.patches_dict = {}
        self.build_requires = []
        self.requires = []
        self.conflicts = []
        self.obsoletes = []
        self.provides = []
        self.recommends = []
        self.suggests = []
        self.supplements = []
        self.enhances = []
        self.macros = {"nil": ""}

        self.packages = []

    @property
    def packages_dict(self) -> dict[str, Package]:
        """All packages in this RPM spec as a dictionary.

        You can access the individual packages by their package name, e.g.,

        git_spec.packages_dict['git-doc']

        """
        assert self.packages
        return dict(zip([package.name for package in self.packages], self.packages))

    @classmethod
    def from_file(cls, filename: str) -> Spec:
        """Creates a new Spec object from a given file.

        :param filename: The path to the spec file.
        :return: A new Spec object.
        """

        spec = cls()
        with open(filename, "r", encoding="utf-8") as f:
            parse_context = {"current_subpackage": None}
            for line in f:
                spec, parse_context = _parse(spec, parse_context, line.rstrip())
        return spec

    @classmethod
    def from_string(cls, string: str) -> Spec:
        """Creates a new Spec object from a given string.

        :param string: The contents of a spec file.
        :return: A new Spec object.
        """

        spec = cls()
        parse_context = {"current_subpackage": None}
        for line in string.splitlines():
            spec, parse_context = _parse(spec, parse_context, line)
        return spec


def replace_macros(string: str, spec: Spec, max_attempts: int = 1000) -> str:
    """Replace all macros in given string with corresponding values.

    Note: If macros are not defined in the spec file, this won't try to
    expand them.

    For example, a string '%{name}-%{version}.tar.gz' will be transformed to 'foo-2.0.tar.gz'.

    :param string A string containing macros that you want to be replaced.
    :param spec A Spec object. Definitions in that spec file will be used to replace macros.
    :param max_attempts If reached, raises a RuntimeError.

    :return A string where all macros in given input are substituted as good as possible.

    """
    assert isinstance(spec, Spec)

    def is_conditional_macro(macro: str) -> bool:
        return macro.startswith(("?", "!"))

    def is_optional_macro(macro: str) -> bool:
        return macro.startswith("?")

    def is_negation_macro(macro: str) -> bool:
        return macro.startswith("!")

    def get_macro_value(macro: str, default: str = "") -> str:
        dict_value = spec.macros.get(macro)
        if dict_value is not None:
            return dict_value
        missing_value = object()
        attr_value = getattr(spec, macro, missing_value)
        if attr_value is missing_value or attr_value is None:
            return default
        return str(cast(object, attr_value))

    def get_replacement_string(macro_name: str, original: str) -> str:
        # pylint: disable=too-many-return-statements
        if is_conditional_macro(macro_name) and spec:
            parts = macro_name[1:].split(sep=":", maxsplit=1)
            assert parts, "Expected a ':' in macro name'"
            macro = parts[0]
            if is_optional_macro(macro_name):
                if hasattr(spec, macro) or macro in spec.macros:
                    if len(parts) == 2:
                        return parts[1]

                    if macro in spec.macros:
                        return spec.macros[macro]

                    if hasattr(spec, macro):
                        attr_value = cast(object, getattr(spec, macro))
                        return "" if attr_value is None else str(attr_value)

                    raise AssertionError("Unreachable")

                return ""

            if is_negation_macro(macro_name):
                if len(parts) == 2:
                    return parts[1]

                return get_macro_value(macro, "")

        if spec:
            macro_value = spec.macros.get(macro_name)
            if macro_value is not None:
                return macro_value
            attr_value = cast(object, getattr(spec, macro_name, None))
            if attr_value is not None:
                return str(attr_value)

        return original

    def replace_once(value: str) -> str:
        parts: list[str] = []
        macro_ends = _braced_macro_ends(value)
        previous_end = 0
        for match in _macro_pattern.finditer(value):
            start, end = match.span()
            if start < previous_end:
                continue

            if match[0] == "%{":
                macro_end = macro_ends.get(start)
                if macro_end is None:
                    continue
                macro_name = value[end : macro_end - 1]
                end = macro_end
            else:
                macro_name = value[start + 1 : end]

            parts.append(value[previous_end:start])
            parts.append(get_replacement_string(macro_name, value[start:end]))
            previous_end = end

        parts.append(value[previous_end:])
        return "".join(parts)

    for _ in range(max_attempts):
        result = replace_once(string)
        if result == string:
            return result
        string = result

    raise RuntimeError("max_attempts reached. Aborting")
