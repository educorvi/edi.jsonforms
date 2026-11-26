from edi.jsonforms.content.common import IFormElement
from edi.jsonforms.content.selection_field import ISelectionField
from edi.jsonforms.views.common import create_id
from edi.jsonforms.views.common import get_option_name
from edi.jsonforms.views.common import get_path
from edi.jsonforms.views.common import single_answer_types
from edi.jsonforms.views.common import string_type_fields
from edi.jsonforms.views.pydantic_models.BaseFormElementModel import BaseFormElementModel
from edi.jsonforms.views.pydantic_models.FormProperties import FormProperties
from plone import api
from plone.base.utils import safe_hasattr
from typing import Any
from z3c.relationfield.relation import RelationValue

import copy
import itertools
import logging


# from plone.base.utils import safe_hasattr

logger = logging.getLogger(__name__)


def check_for_dependencies(model: IFormElement, is_single_view: bool) -> list[RelationValue]:
    """Return the model's dependency relations, except in single view."""
    if is_single_view:
        return []
    return api.relation.get(source=model, relationship="dependencies") if safe_hasattr(model, "dependencies") else []


def get_dependencies_of_closest_ancestor_with_dependencies(
    model: BaseFormElementModel,
) -> tuple[list[IFormElement], bool]:
    """
    returns a shallow copy of the dependencies of the closest ancestor with
        dependencies, if there is no ancestor with dependencies, an empty list
        is returned
    """
    parent = model.parent
    while parent:
        if safe_hasattr(parent, "dependencies") and parent.dependencies:
            return copy.copy(parent.dependencies), getattr(parent, "dependency_connection_and", False)
        parent = parent.parent
    return [], False


# def add_dependent_required(parent: BaseFormElementModel, child: BaseFormElementModel):
def add_dependent_required(  # noqa: C901
    formProperties: FormProperties,
    child: BaseFormElementModel,
    is_extended_schema: bool = False,
    reference=None,
):
    """
    this method changes dependentRequired or/and allOf of the parent based on the
        dependencies of the child model
    dependentRequired is changed if the child's dependency is not an Option inside
        a SelectionField
    allOf is changed if the child's dependency is an Option inside a SelectionField
    :param formProperties: the properties that will be set to the form at the end
        of generation.
    :param child: the model which is required and dependent on other models
    """
    # schema = self.jsonschema  # TODO make this dependent on schema parameter?
    #     (if present take schema, change calls accordingly) (at the end of this
    #     function the current schema is needed as backup in case all dependencies
    #     are invalid)
    # dependencies = copy.copy(child.get_dependencies())
    # dependencies.extend(getattr(child_object, "parent_dependencies", []))

    # copy 'allOf' and 'dependentRequired' to check that at least one of them changed
    allof_copy = copy.deepcopy(formProperties.allOf)
    dependentrequired_copy = copy.deepcopy(formProperties.dependentRequired)

    dependencies = child.get_dependencies()
    and_if_then_statement = {"if": {}, "then": {}}  # stays emtpy if connection_type is "or"
    for i, dep in enumerate(dependencies):
        try:
            dep = dep.to_object
            if dep is None:
                continue
        except Exception:
            # dependency got deleted, plone error, ignore this dependency
            logger.warning(f"Dependency of {child.get_id()} could not be accessed, probably because it got deleted.")
            continue

        if dep.portal_type == "Option":
            dep_path = get_path(dep.aq_parent, reference=reference)
        else:
            dep_path = get_path(dep, reference=reference)

        def create_statement(obj, obj_path) -> dict:  # noqa: C901
            """
            creates hiearchy of path as a statement (use in if or then)
            if portal_type of obj is not Option and only one 'properties' in
                path, no 'properties' key is created
            """
            props = obj_path.split("/")[1:]  # split and remove first empty element
            # if props.count("properties") == 1 and obj.portal_type != "Option":
            #     statement = {"required": [props[-1]]}
            # else:
            statement = {}
            cur_statement = statement
            # properties/arrayyy/items/properties/pflichtfeld-in-array
            for i, p in enumerate(props):
                if p == "properties" and (
                    (i < len(props) - 2 and obj.portal_type != "Option")
                    or (i < len(props) - 1 and obj.portal_type == "Option")
                ):
                    cur_statement[p] = {}
                    cur_statement["required"] = [props[i + 1]]
                    cur_statement = cur_statement[p]
                elif i < len(props) - 2:
                    cur_statement[p] = {}
                    cur_statement = cur_statement[p]
                else:  # last element
                    if obj.portal_type == "Option":
                        if obj.aq_parent.answer_type in single_answer_types:
                            cur_statement[p] = {"const": get_option_name(obj)}
                        else:
                            cur_statement[p] = {"contains": {"const": get_option_name(obj)}}
                    elif obj.portal_type == "Field":
                        if obj.answer_type == "boolean":
                            cur_statement[p] = {props[-1]: {"const": True}}
                        else:
                            if obj.answer_type in string_type_fields:
                                cur_statement[p] = {props[-1]: {"minLength": 1}}
                        cur_statement["required"] = [props[-1]]
                    elif obj.portal_type == "SelectionField" and obj.answer_type in single_answer_types:
                        cur_statement["required"] = [props[-1]]
                    elif obj.portal_type in ["SelectionField", "Array"]:
                        cur_statement["required"] = [props[-1]]
                        cur_statement[p] = {props[-1]: {"minItems": 1}}
                    else:
                        cur_statement["required"] = [props[-1]]
                    break
            return statement

        if_statement = {"if": create_statement(dep, dep_path)}
        then_statement = {
            "then": create_statement(child.form_element, get_path(child.form_element, reference=reference))
        }
        if is_extended_schema:
            else_statement = create_else_statement(child.form_element)
            if else_statement:
                if_statement["else"] = else_statement

        if not child.dependency_connection_and:
            if_then = {**if_statement, **then_statement}
            formProperties.update_allOf([if_then])
        else:
            if i == 0:  # then_statement is always the same, only update once
                and_if_then_statement.update(then_statement)

            and_if_then_statement = combine_statements(and_if_then_statement, if_statement)

            if i == len(dependencies) - 1:
                formProperties.update_allOf([and_if_then_statement])
    # Check that at least one dependency wasn't deleted so that 'allOf' and/or
    #     'dependentRequired' changed.
    # Otherwise add child_object to required-list of the schema, because it is
    #     required and not dependent required, if it has no valid dependencies anymore
    if allof_copy == formProperties.allOf and dependentrequired_copy == formProperties.dependentRequired:
        formProperties.update_required([child.get_id()])


def combine_statements(statements: dict, new_statement: dict) -> dict:
    combined = statements.copy()
    if isinstance(new_statement, dict) and isinstance(combined, dict):
        for key, value in new_statement.items():
            if key not in combined:
                combined[key] = value
            else:
                if key == "contains":
                    return {"allOf": [statements, new_statement]}
                else:
                    combined_statements = combine_statements(combined[key], value)
                    if "allOf" in combined_statements and len(combined_statements.keys()) == 1:
                        combined[key] = combined_statements
                    else:
                        combined[key] = combined_statements
    elif isinstance(new_statement, list) and isinstance(combined, list):
        combined.extend(new_statement)
    else:
        logger.warning("Cannot combine statements: incompatible types %s and %s", type(combined), type(new_statement))
    return combined


def create_else_statement(child_object: IFormElement) -> dict:
    if child_object.portal_type == "Field" and child_object.answer_type in string_type_fields:
        return {"properties": {create_id(child_object): {"maxLength": 0}}}
    return {}


def add_dependent_options(
    selectionfield: ISelectionField,
    is_single_view: bool,
    formProperties: FormProperties,
    options_list: list[str],
):
    """
    this method computes the allOf statement for dependent options of a
        selectionfield and adds it to the form
    """
    if is_single_view:
        return

    formProperties.update_allOf(get_dependent_options(selectionfield, is_single_view, options_list))


def get_dependent_options(  # noqa: C901
    selectionfield: ISelectionField, is_single_view: bool, options_list: list[str]
) -> list[dict[str, Any]]:
    """Restrict the base enum only for combinations that leave options unavailable."""
    allof_list = []
    options = selectionfield.restrictedTraverse("@@contentlisting")()
    parent_object_id = create_id(selectionfield)
    dependency_dict: dict[tuple[str, bool], dict[str, set[str]]] = {}
    show_always: set[str] = set()
    dependent_options: set[str] = set()
    base_options = set(options_list)

    for option in options:
        if option.portal_type != "Option":
            continue
        option = option.getObject()
        option_name = get_option_name(option)
        if option_name not in base_options:
            continue
        dependencies = check_for_dependencies(option, is_single_view)
        if not dependencies:
            show_always.add(option_name)
            continue
        dependent_options.add(option_name)
        for relation in dependencies:
            try:
                dependency = relation.to_object
            except Exception:
                logger.warning("Dependency of option %s could not be accessed.", option.getId())
                continue
            if dependency is None:
                show_always.add(option_name)
                continue
            source = dependency.aq_parent
            key = (create_id(source), source.answer_type not in single_answer_types)
            dependency_dict.setdefault(key, {}).setdefault(get_option_name(dependency), set()).add(option_name)

    possibilities = []
    for (_, is_multi), triggers in dependency_dict.items():
        if is_multi:
            possibilities.append(
                [subset for size in range(len(triggers) + 1) for subset in itertools.combinations(triggers, size)]
            )
        else:
            possibilities.append([(), *((trigger,) for trigger in triggers)])

    for combination in itertools.product(*possibilities):
        properties = {}
        required = []
        allowed = (base_options - dependent_options) | show_always
        for ((source_id, is_multi), triggers), selected in zip(dependency_dict.items(), combination, strict=True):
            for trigger in selected:
                allowed.update(triggers[trigger])
            if selected:
                required.append(source_id)

            if is_multi:
                checks: list[dict[str, Any]] = [{"contains": {"const": trigger}} for trigger in selected]
                unselected = [trigger for trigger in triggers if trigger not in selected]
                if unselected:
                    checks.append({"not": {"contains": {"enum": unselected}}})
                properties[source_id] = checks[0] if len(checks) == 1 else {"allOf": checks}
            elif selected:
                properties[source_id] = {"const": selected[0]}
            else:
                properties[source_id] = {"not": {"enum": list(triggers)}}

        if allowed == base_options:
            continue
        ordered_options = [option for option in options_list if option in allowed]
        restriction: dict[str, Any] = {"enum": ordered_options} if ordered_options else {"not": {}}
        if selectionfield.answer_type not in single_answer_types:
            restriction = {"items": restriction}
        if_dict: dict[str, Any] = {"properties": properties}
        if required:
            if_dict["required"] = required
        allof_list.append({"if": if_dict, "then": {"properties": {parent_object_id: restriction}}})
    return allof_list
