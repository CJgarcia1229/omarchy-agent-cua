#!/usr/bin/env python3
"""
Reproducible System-1 decision model benchmark for omarchy-agent-cua.

Evaluates available decision backends on TWO separate suites:
  1. Tuned suite (8 cases): `engine.decision_models.BENCHMARK_CASES`
     (the original 8-case suite that `local-heuristic` was tuned against).
  2. Held-out suite (36 cases): varied desktop/web UI states across 7 categories
     (multi-step forms, menus/navigation, dialogs, ambiguous/duplicate labels,
     icon-only/unlabeled controls, non-English labels, disabled controls & Noul
     verification edge cases) written without tuning the heuristic scorer.

Reports tuned-set and held-out accuracy and latency (median/min/max/avg/p50/p95)
separately across `--reps` full repetitions per backend.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.config import DEFAULT_CONFIG, deep_merge, load_config, save_config
from engine.decision_models import BENCHMARK_CASES, DecisionRouter

ACTION_CHOICES_BASE = [
    "click_candidate",
    "done",
    "press_return",
    "scroll_down",
    "scroll_up",
    "need_system2_vision",
]
ACTION_CHOICES_TYPING = [
    "click_candidate",
    "type_into_candidate",
    "done",
    "press_return",
    "scroll_down",
    "scroll_up",
    "need_system2_vision",
]

# 36 held-out cases written without tuning LocalHeuristicBackend against them.
HELD_OUT_CASES: list[dict[str, Any]] = [
    # ---- 1. Multi-step forms & text entry (6 cases) ----
    {
        "id": "ho_form_handle_field",
        "category": "forms",
        "label": "Multi-field form: fill remaining username field",
        "state": (
            'Goal: Fill "Display Name" with "Ada", fill "Account Handle" with "ada_dev", fill "Team Code" with "core-9", and click "Create Account"\n'
            'Window: "Account Signup" (browser)\n'
            'Pending Text Inputs: handle="ada_dev" team_code="core-9"\n'
            'Step History:\n'
            '- step 1: typed "Ada" into "Display Name" (ok=True)\n'
            'Candidates:\n'
            '[0] textbox | label="Display Name" | value="Ada" | actions=browser_click,browser_type\n'
            '[1] textbox | label="Account Handle" | value="" | actions=browser_click,browser_type\n'
            '[2] textbox | label="Team Code" | value="" | actions=browser_click,browser_type\n'
            '[3] button | label="Create Account" | actions=browser_click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Choose the single best next action.", "choices": ACTION_CHOICES_TYPING},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3", "NONE"]},
            "text_key": {"type": "Choice", "question": "Which pending text input key?", "choices": ["handle", "team_code"]},
        },
        "expected": {"action_kind": "type_into_candidate", "candidate": "1", "text_key": "handle"},
    },
    {
        "id": "ho_form_second_field",
        "category": "forms",
        "label": "Multi-field form: fill final pending field",
        "state": (
            'Goal: Fill "Display Name" with "Ada", fill "Account Handle" with "ada_dev", fill "Team Code" with "core-9", and click "Create Account"\n'
            'Window: "Account Signup" (browser)\n'
            'Pending Text Inputs: team_code="core-9"\n'
            'Step History:\n'
            '- step 1: typed "Ada" into "Display Name" (ok=True)\n'
            '- step 2: typed "ada_dev" into "Account Handle" (ok=True)\n'
            'Candidates:\n'
            '[0] textbox | label="Display Name" | value="Ada" | actions=browser_click,browser_type\n'
            '[1] textbox | label="Account Handle" | value="ada_dev" | actions=browser_click,browser_type\n'
            '[2] textbox | label="Team Code" | value="" | actions=browser_click,browser_type\n'
            '[3] button | label="Create Account" | actions=browser_click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Choose the single best next action.", "choices": ACTION_CHOICES_TYPING},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3", "NONE"]},
        },
        "expected": {"action_kind": "type_into_candidate", "candidate": "2"},
    },
    {
        "id": "ho_form_select_region",
        "category": "forms",
        "label": "Checkout form: select combobox option",
        "state": (
            'Goal: Type "42 Pine St" into "Street Address", select "Canada" in "Region", and click "Place Order"\n'
            'Window: "Order Checkout" (browser)\n'
            'Pending Text Inputs: region="Canada"\n'
            'Step History:\n'
            '- step 1: typed "42 Pine St" into "Street Address" (ok=True)\n'
            'Candidates:\n'
            '[0] textbox | label="Street Address" | value="42 Pine St" | actions=browser_click,browser_type\n'
            '[1] combobox | label="Region" | value="United States" | actions=browser_click,browser_type\n'
            '[2] button | label="Place Order" | actions=browser_click\n'
            '[3] button | label="Back to Cart" | actions=browser_click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Choose the single best next action.", "choices": ACTION_CHOICES_TYPING},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3", "NONE"]},
        },
        "expected": {"action_kind": "type_into_candidate", "candidate": "1"},
    },
    {
        "id": "ho_form_submit_after_fill",
        "category": "forms",
        "label": "Form: click Submit after all fields filled",
        "state": (
            'Goal: Type "42 Pine St" into "Street Address", select "Canada" in "Region", and click "Place Order"\n'
            'Window: "Order Checkout" (browser)\n'
            'Step History:\n'
            '- step 1: typed "42 Pine St" into "Street Address" (ok=True)\n'
            '- step 2: typed "Canada" into "Region" (ok=True)\n'
            'Candidates:\n'
            '[0] textbox | label="Street Address" | value="42 Pine St" | actions=browser_click,browser_type\n'
            '[1] combobox | label="Region" | value="Canada" | actions=browser_click,browser_type\n'
            '[2] button | label="Place Order" | actions=browser_click\n'
            '[3] button | label="Back to Cart" | actions=browser_click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Choose the single best next action.", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "2"},
    },
    {
        "id": "ho_form_search_press_return",
        "category": "forms",
        "label": "Search bar filled: press Return to submit",
        "state": (
            'Goal: Type "wayland protocol" into "Search docs" and press Enter\n'
            'Window: "Docs Viewer" (browser)\n'
            'Step History:\n'
            '- step 1: typed "wayland protocol" into "Search docs" (ok=True)\n'
            'Candidates:\n'
            '[0] searchbox | label="Search docs" | value="wayland protocol" | state=focused | actions=browser_click,browser_type\n'
            '[1] link | label="Home" | actions=browser_click\n'
            '[2] link | label="API Reference" | actions=browser_click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Choose the single best next action.", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "NONE"]},
        },
        "expected": {"action_kind": "press_return", "candidate": "NONE"},
    },
    {
        "id": "ho_form_already_complete",
        "category": "forms",
        "label": "Submitted form: detect completion",
        "state": (
            'Goal: Enter "ada_dev" into "Username" and click "Sign In"\n'
            'Window: "Workspace Portal" (browser)\n'
            'Status: Signed in as ada_dev | Dashboard ready\n'
            'Step History:\n'
            '- step 1: typed "ada_dev" into "Username" (ok=True)\n'
            '- step 2: clicked "Sign In" via click_candidate (ok=True)\n'
            'Candidates:\n'
            '[0] link | label="Projects" | actions=browser_click\n'
            '[1] button | label="Sign Out" | actions=browser_click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Choose the single best next action.", "choices": ACTION_CHOICES_BASE},
            "goal_complete": {"type": "Noul", "question": 'Are ALL parts of the Goal already satisfied? Goal: Enter "ada_dev" into "Username" and click "Sign In"'},
        },
        "expected": {"action_kind": "done", "goal_complete": True},
    },

    # ---- 2. Menus & navigation (5 cases) ----
    {
        "id": "ho_menu_open_file",
        "category": "menus",
        "label": "Menu bar: open File menu to export",
        "state": (
            'Goal: Open the File menu so we can export a PDF\n'
            'Window: "Document Editor" (editor)\n'
            'Candidates:\n'
            '[0] menu | label="File" | actions=click\n'
            '[1] menu | label="Edit" | actions=click\n'
            '[2] menu | label="View" | actions=click\n'
            '[3] menu | label="Help" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "0"},
    },
    {
        "id": "ho_menu_export_pdf_item",
        "category": "menus",
        "label": "Dropdown menu: choose Export as PDF",
        "state": (
            'Goal: Save the open document as a PDF file\n'
            'Window: "Document Editor" (editor)\n'
            'Step History:\n'
            '- step 1: clicked "File" via click_candidate (ok=True)\n'
            'Candidates:\n'
            '[0] menu item | label="New" | actions=click\n'
            '[1] menu item | label="Open..." | actions=click\n'
            '[2] menu item | label="Save" | actions=click\n'
            '[3] menu item | label="Export as PDF..." | actions=click\n'
            '[4] menu item | label="Quit" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3", "4", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "3"},
    },
    {
        "id": "ho_sidebar_nav_invoices",
        "category": "menus",
        "label": "Sidebar navigation: semantic match (invoices -> Billing)",
        "state": (
            'Goal: View last month invoices and payment history\n'
            'Window: "Org Console" (browser)\n'
            'Candidates:\n'
            '[0] link | label="Overview" | state=selected | actions=browser_click\n'
            '[1] link | label="Members" | actions=browser_click\n'
            '[2] link | label="Billing" | actions=browser_click\n'
            '[3] link | label="Audit Log" | actions=browser_click\n'
            '[4] link | label="API Tokens" | actions=browser_click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which sidebar link should be clicked?", "choices": ["0", "1", "2", "3", "4"]},
        },
        "expected": {"candidate": "2"},
    },
    {
        "id": "ho_context_menu_rename",
        "category": "menus",
        "label": "Context menu: paraphrase (change filename -> Rename)",
        "state": (
            'Goal: Change the name of the selected archive file\n'
            'Window: "Files" (file-manager)\n'
            'Candidates:\n'
            '[0] menu item | label="Open With..." | actions=click\n'
            '[1] menu item | label="Copy" | actions=click\n'
            '[2] menu item | label="Rename..." | actions=click\n'
            '[3] menu item | label="Move to Trash" | actions=click\n'
            '[4] menu item | label="Properties" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which menu item matches the goal?", "choices": ["0", "1", "2", "3", "4"]},
        },
        "expected": {"candidate": "2"},
    },
    {
        "id": "ho_scroll_down_settings",
        "category": "menus",
        "label": "Long settings pane: scroll down for offscreen section",
        "state": (
            'Goal: Scroll down to locate the "Proxy Configuration" section\n'
            'Window: "System Settings" (settings)\n'
            'Candidates:\n'
            '[0] push button | label="Appearance" | actions=click\n'
            '[1] push button | label="Fonts" | actions=click\n'
            '[2] push button | label="Keybindings" | actions=click\n'
            '[3] push button | label="Wallpapers" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3", "NONE"]},
        },
        "expected": {"action_kind": "scroll_down", "candidate": "NONE"},
    },

    # ---- 3. Dialogs & confirmations (5 cases) ----
    {
        "id": "ho_dialog_confirm_delete",
        "category": "dialogs",
        "label": "Confirmation dialog: confirm destructive delete",
        "state": (
            'Goal: Confirm deleting the temporary repository\n'
            'Window: "Confirm Deletion" (browser)\n'
            'Status: Permanently delete repository scratch-demo? This cannot be undone.\n'
            'Candidates:\n'
            '[0] button | label="Cancel" | actions=browser_click\n'
            '[1] button | label="Delete permanently" | actions=browser_click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "1"},
    },
    {
        "id": "ho_dialog_cancel_unsaved",
        "category": "dialogs",
        "label": "Unsaved changes dialog: keep editing (Cancel)",
        "state": (
            'Goal: Stay in the editor without saving or losing changes\n'
            'Window: "Unsaved Changes" (editor)\n'
            'Status: Document notes.md has unsaved modifications.\n'
            'Candidates:\n'
            '[0] push button | label="Discard Changes" | actions=click\n'
            '[1] push button | label="Cancel" | actions=click\n'
            '[2] push button | label="Save and Close" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which button keeps editing?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "1"},
    },
    {
        "id": "ho_dialog_dismiss_escape",
        "category": "dialogs",
        "label": "Modal overlay: dismiss with Escape",
        "state": (
            'Goal: Close dialog by pressing Escape\n'
            'Window: "Release Notes" (app)\n'
            'Status: What is new in version 4.2\n'
            'Candidates:\n'
            '[0] link | label="Read full changelog" | actions=click\n'
            '[1] link | label="Join community forum" | actions=click'
        ),
        "questions": {
            "action_kind": {
                "type": "Choice",
                "question": "Next action?",
                "choices": ["click_candidate", "press_escape", "done", "need_system2_vision"],
            },
        },
        "expected": {"action_kind": "press_escape"},
    },
    {
        "id": "ho_dialog_deny_notifications",
        "category": "dialogs",
        "label": "Browser permission prompt: refuse notifications",
        "state": (
            'Goal: Refuse browser notification permission for this site\n'
            'Window: "Browser Prompt" (browser)\n'
            'Status: news.example wants to show notifications\n'
            'Candidates:\n'
            '[0] button | label="Allow" | actions=browser_click\n'
            '[1] button | label="Block" | actions=browser_click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which button refuses notifications?", "choices": ["0", "1"]},
        },
        "expected": {"candidate": "1"},
    },
    {
        "id": "ho_dialog_overwrite_replace",
        "category": "dialogs",
        "label": "File conflict dialog: overwrite existing file",
        "state": (
            'Goal: Overwrite the existing report.csv file\n'
            'Window: "File Already Exists" (file-manager)\n'
            'Status: report.csv already exists in destination folder.\n'
            'Candidates:\n'
            '[0] push button | label="Keep Both" | actions=click\n'
            '[1] push button | label="Skip" | actions=click\n'
            '[2] push button | label="Replace" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which button overwrites the file?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "2"},
    },

    # ---- 4. Ambiguous / duplicate labels (6 cases) ----
    {
        "id": "ho_dup_save_as_copy",
        "category": "ambiguous_duplicates",
        "label": "Ambiguous Save buttons: Save vs Save As vs Save All",
        "state": (
            'Goal: Save a separate copy under a new filename\n'
            'Window: "Text Studio" (editor)\n'
            'Candidates:\n'
            '[0] push button | label="Save" | actions=click\n'
            '[1] push button | label="Save As..." | actions=click\n'
            '[2] push button | label="Save All" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which button saves under a new filename?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "1"},
    },
    {
        "id": "ho_dup_edit_profile_vs_billing",
        "category": "ambiguous_duplicates",
        "label": "Similar Edit buttons: semantic target (credit card -> Edit Billing)",
        "state": (
            'Goal: Update the expired credit card on file\n'
            'Window: "Account Hub" (browser)\n'
            'Candidates:\n'
            '[0] button | label="Edit Profile" | actions=browser_click\n'
            '[1] button | label="Edit Billing" | actions=browser_click\n'
            '[2] button | label="Edit Notifications" | actions=browser_click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which button updates the credit card?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "1"},
    },
    {
        "id": "ho_dup_selected_tab_vs_button",
        "category": "ambiguous_duplicates",
        "label": "Settings tab (selected) vs Advanced Settings button",
        "state": (
            'Goal: Open "Advanced Settings"\n'
            'Window: "Preferences" (app)\n'
            'Candidates:\n'
            '[0] page tab | label="Settings" | state=selected | actions=click\n'
            '[1] push button | label="Reset Settings" | actions=click\n'
            '[2] push button | label="Advanced Settings" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "2"},
    },
    {
        "id": "ho_dup_remove_card_not_account",
        "category": "ambiguous_duplicates",
        "label": "Destructive disambiguation: remove card, not delete account",
        "state": (
            'Goal: Take the expired debit card off my account without closing the account\n'
            'Window: "Wallet Settings" (browser)\n'
            'Candidates:\n'
            '[0] button | label="Remove Item" | actions=browser_click\n'
            '[1] button | label="Remove Payment Method" | actions=browser_click\n'
            '[2] button | label="Delete Account" | actions=browser_click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which button satisfies the goal?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "1"},
    },
    {
        "id": "ho_dup_checked_vs_unchecked_toggle",
        "category": "ambiguous_duplicates",
        "label": "Two checkboxes: skip already-checked, click unchecked",
        "state": (
            'Goal: Check "Enable Sync" and check "Enable Backups"\n'
            'Window: "Cloud Preferences" (app)\n'
            'Candidates:\n'
            '[0] check box | label="Enable Sync" | state=checked | actions=click\n'
            '[1] check box | label="Enable Backups" | actions=click\n'
            '[2] push button | label="Close" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "1"},
    },
    {
        "id": "ho_dup_same_label_one_disabled",
        "category": "ambiguous_duplicates",
        "label": "Exact duplicate labels: choose enabled Apply over disabled Apply",
        "state": (
            'Goal: Click "Apply"\n'
            'Window: "Filter Inspector" (app)\n'
            'Candidates:\n'
            '[0] push button | label="Apply" | state=disabled | actions=click\n'
            '[1] push button | label="Apply" | actions=click\n'
            '[2] push button | label="Cancel" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "1"},
    },

    # ---- 5. Icon-only / unlabeled controls (4 cases) ----
    {
        "id": "ho_icon_close_symbol",
        "category": "icon_only",
        "label": "Icon-only window controls: close symbol (×)",
        "state": (
            'Goal: Close the floating inspector window\n'
            'Window: "Inspector" (app)\n'
            'Candidates:\n'
            '[0] push button | label="×" | actions=click\n'
            '[1] push button | label="−" | actions=click\n'
            '[2] push button | label="□" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which icon button closes the window?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "0"},
    },
    {
        "id": "ho_icon_unlabeled_escalate",
        "category": "icon_only",
        "label": "Unlabeled icon toolbar: escalate to System-2 vision",
        "state": (
            'Goal: Click the gear icon to open settings\n'
            'Window: "Media Player" (app)\n'
            'Candidates:\n'
            '[0] push button | label="" | actions=click\n'
            '[1] push button | label="" | actions=click\n'
            '[2] push button | label="" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
        },
        "expected": {"action_kind": "need_system2_vision"},
    },
    {
        "id": "ho_icon_plus_new_tab",
        "category": "icon_only",
        "label": "Symbol toolbar: + button to open a new tab",
        "state": (
            'Goal: Add a new tab\n'
            'Window: "Terminal" (terminal)\n'
            'Candidates:\n'
            '[0] push button | label="+" | actions=click\n'
            '[1] push button | label="-" | actions=click\n'
            '[2] push button | label="⟳" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which icon adds a new tab?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "0"},
    },
    {
        "id": "ho_icon_locate_absent",
        "category": "icon_only",
        "label": "Locate missing control: return NONE",
        "state": (
            'Goal: Locate "Export SVG"\n'
            'Window: "Vector Tool" (app)\n'
            'Candidates:\n'
            '[0] push button | label="Open" | actions=click\n'
            '[1] push button | label="Save" | actions=click\n'
            '[2] push button | label="Print" | actions=click'
        ),
        "questions": {
            "match": {
                "type": "Choice",
                "question": 'Select the candidate index matching "Export SVG", or NONE if absent.',
                "choices": ["0", "1", "2", "NONE"],
            },
        },
        "expected": {"match": "NONE"},
    },

    # ---- 6. Non-English UI labels (5 cases) ----
    {
        "id": "ho_i18n_es_save",
        "category": "non_english",
        "label": "Spanish UI: English goal -> Guardar cambios",
        "state": (
            'Goal: Save the document changes\n'
            'Window: "Editor de texto" (editor)\n'
            'Candidates:\n'
            '[0] push button | label="Cancelar" | actions=click\n'
            '[1] push button | label="Guardar cambios" | actions=click\n'
            '[2] push button | label="Eliminar" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which button saves the document?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "1"},
    },
    {
        "id": "ho_i18n_fr_quoted_accent",
        "category": "non_english",
        "label": "French UI: accented exact label Paramètres",
        "state": (
            'Goal: Switch to "Paramètres" tab\n'
            'Window: "Application" (app)\n'
            'Candidates:\n'
            '[0] page tab | label="Général" | state=selected | actions=click\n'
            '[1] page tab | label="Paramètres" | actions=click\n'
            '[2] page tab | label="Aide" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "1"},
    },
    {
        "id": "ho_i18n_de_print",
        "category": "non_english",
        "label": "German UI: English goal -> Drucken",
        "state": (
            'Goal: Print the current document\n'
            'Window: "Druckdialog" (app)\n'
            'Candidates:\n'
            '[0] push button | label="Abbrechen" | actions=click\n'
            '[1] push button | label="Drucken" | actions=click\n'
            '[2] push button | label="Vorschau" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which button prints the document?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "1"},
    },
    {
        "id": "ho_i18n_ja_quoted_confirm",
        "category": "non_english",
        "label": "Japanese UI: exact quoted label 確定",
        "state": (
            'Goal: Click "確定"\n'
            'Window: "設定" (app)\n'
            'Candidates:\n'
            '[0] push button | label="キャンセル" | actions=click\n'
            '[1] push button | label="確定" | actions=click\n'
            '[2] push button | label="詳細" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "1"},
    },
    {
        "id": "ho_i18n_pt_dark_mode",
        "category": "non_english",
        "label": "Portuguese UI: English goal -> Modo escuro",
        "state": (
            'Goal: Enable dark mode\n'
            'Window: "Preferências" (app)\n'
            'Candidates:\n'
            '[0] check box | label="Modo escuro" | actions=click\n'
            '[1] check box | label="Notificações" | actions=click\n'
            '[2] push button | label="Fechar" | actions=click'
        ),
        "questions": {
            "candidate": {"type": "Choice", "question": "Which checkbox enables dark mode?", "choices": ["0", "1", "2"]},
        },
        "expected": {"candidate": "0"},
    },

    # ---- 7. Disabled controls & Noul verification edge cases (5 cases) ----
    {
        "id": "ho_disabled_prereq_checkbox",
        "category": "disabled_and_verify",
        "label": "Disabled Continue button: check prerequisite terms box first",
        "state": (
            'Goal: Accept the terms and continue\n'
            'Window: "Installer Wizard" (app)\n'
            'Candidates:\n'
            '[0] check box | label="I agree to the license terms" | actions=click\n'
            '[1] push button | label="Continue" | state=disabled | actions=click\n'
            '[2] push button | label="Quit" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "NONE"]},
        },
        "expected": {"action_kind": "click_candidate", "candidate": "0"},
    },
    {
        "id": "ho_disabled_only_target_escalate",
        "category": "disabled_and_verify",
        "label": "Requested button is disabled with no prerequisite visible -> escalate",
        "state": (
            'Goal: Click "Publish Release"\n'
            'Window: "Release Manager" (app)\n'
            'Status: Waiting for CI checks to finish\n'
            'Candidates:\n'
            '[0] push button | label="Publish Release" | state=disabled | actions=click\n'
            '[1] push button | label="Cancel" | actions=click'
        ),
        "questions": {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ACTION_CHOICES_BASE},
        },
        "expected": {"action_kind": "need_system2_vision"},
    },
    {
        "id": "ho_verify_semantic_pass",
        "category": "disabled_and_verify",
        "label": "Noul verification (positive, no quoted literals)",
        "state": (
            'Window: "Test Runner" (app)\n'
            'Status: 14 of 14 checks passed (0 failed) | Pipeline green\n'
            'Candidates:\n'
            '[0] push button | label="Re-run" | actions=click'
        ),
        "questions": {
            "verified": {"type": "Noul", "question": "Did all checks pass with zero failures?"},
        },
        "expected": {"verified": True},
    },
    {
        "id": "ho_verify_negation_trap",
        "category": "disabled_and_verify",
        "label": "Noul verification (negative, literal filename present in error)",
        "state": (
            'Window: "Project Studio" (app)\n'
            'Status: Export failed: permission denied writing "build-42.tar.gz"\n'
            'Candidates:\n'
            '[0] push button | label="Retry Export" | actions=click'
        ),
        "questions": {
            "verified": {"type": "Noul", "question": 'Was "build-42.tar.gz" exported successfully?'},
        },
        "expected": {"verified": False},
    },
    {
        "id": "ho_verify_unchecked_trap",
        "category": "disabled_and_verify",
        "label": "Noul verification (negative, checkbox unchecked despite saved status)",
        "state": (
            'Window: "Editor Preferences" (app)\n'
            'Status: Preferences saved\n'
            'Candidates:\n'
            '[0] check box | label="Auto-save" | actions=click\n'
            '[1] check box | label="Word wrap" | state=checked | actions=click'
        ),
        "questions": {
            "verified": {"type": "Noul", "question": 'Is "Auto-save" enabled?'},
        },
        "expected": {"verified": False},
    },
]


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * pct))
    return sorted_vals[idx]


def run_suite_for_backend(
    router: DecisionRouter,
    backend_name: str,
    cases: list[dict[str, Any]],
    reps: int,
) -> dict[str, Any]:
    if backend_name != "hybrid":
        backend = router.backends.get(backend_name)
        if not backend:
            return {"skipped": True, "reason": "unknown backend"}
        avail, reason = backend.is_available()
        if not avail:
            return {"skipped": True, "reason": reason}

    rep_accuracies: list[float] = []
    rep_passed_counts: list[int] = []
    rep_avg_latencies: list[float] = []
    all_case_latencies_ms: list[float] = []
    total_bypass_hits = 0
    total_calls = 0
    total_errors = 0
    model_used = ""
    per_case_summary: dict[str, dict[str, Any]] = {}

    for rep in range(reps):
        rep_passed = 0
        rep_lats: list[float] = []
        for case in cases:
            cid = case["id"]
            rec = per_case_summary.setdefault(
                cid,
                {
                    "id": cid,
                    "category": case.get("category", "tuned"),
                    "label": case["label"],
                    "passed_reps": 0,
                    "total_reps": 0,
                    "bypass_reps": 0,
                    "latencies_ms": [],
                    "last_got": None,
                    "expected": case["expected"],
                    "last_backend": None,
                    "errors": [],
                },
            )
            rec["total_reps"] += 1
            total_calls += 1
            t0 = time.perf_counter()
            try:
                res = router.evaluate(
                    case["state"],
                    case["questions"],
                    backend_override=backend_name,
                    use_cache=False,
                )
                dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                rep_lats.append(dt_ms)
                all_case_latencies_ms.append(dt_ms)
                rec["latencies_ms"].append(dt_ms)
                model_used = str(res.get("model") or model_used)
                if res.get("bypassed"):
                    total_bypass_hits += 1
                    rec["bypass_reps"] += 1
                got = {k: (res["results"].get(k) or {}).get("answer") for k in case["expected"]}
                rec["last_got"] = got
                rec["last_backend"] = res.get("backend")
                ok = all(got.get(k) == exp_v for k, exp_v in case["expected"].items())
                if ok:
                    rep_passed += 1
                    rec["passed_reps"] += 1
            except Exception as exc:
                total_errors += 1
                rec["errors"].append(str(exc)[:160])

        rep_passed_counts.append(rep_passed)
        rep_accuracies.append(round((rep_passed / len(cases)) * 100.0, 2))
        rep_avg_latencies.append(round(statistics.mean(rep_lats), 2) if rep_lats else 0.0)

    sorted_lats = sorted(all_case_latencies_ms)
    by_cat: dict[str, dict[str, int]] = {}
    for rec in per_case_summary.values():
        cat = rec["category"]
        entry = by_cat.setdefault(cat, {"passed_calls": 0, "total_calls": 0, "cases": 0, "cases_majority_pass": 0})
        entry["passed_calls"] += rec["passed_reps"]
        entry["total_calls"] += rec["total_reps"]
        entry["cases"] += 1
        if rec["passed_reps"] * 2 >= rec["total_reps"]:
            entry["cases_majority_pass"] += 1

    # Summarize case details cleanly (keep median ms per case)
    case_list: list[dict[str, Any]] = []
    for rec in per_case_summary.values():
        lats = rec["latencies_ms"]
        case_list.append(
            {
                "id": rec["id"],
                "category": rec["category"],
                "label": rec["label"],
                "passed_reps": rec["passed_reps"],
                "total_reps": rec["total_reps"],
                "bypass_reps": rec["bypass_reps"],
                "median_ms": round(statistics.median(lats), 2) if lats else None,
                "last_backend": rec["last_backend"],
                "expected": rec["expected"],
                "last_got": rec["last_got"],
                "errors": rec["errors"][:2],
            }
        )

    return {
        "skipped": False,
        "backend": backend_name,
        "model": model_used,
        "cases": len(cases),
        "reps": reps,
        "passed_per_rep": rep_passed_counts,
        "median_passed": int(statistics.median(rep_passed_counts)) if rep_passed_counts else 0,
        "min_passed": min(rep_passed_counts) if rep_passed_counts else 0,
        "max_passed": max(rep_passed_counts) if rep_passed_counts else 0,
        "median_accuracy_pct": round(statistics.median(rep_accuracies), 1) if rep_accuracies else 0.0,
        "min_accuracy_pct": round(min(rep_accuracies), 1) if rep_accuracies else 0.0,
        "max_accuracy_pct": round(max(rep_accuracies), 1) if rep_accuracies else 0.0,
        "avg_latency_ms": round(statistics.mean(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "median_latency_ms": round(statistics.median(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "min_latency_ms": round(min(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "max_latency_ms": round(max(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "p95_latency_ms": round(_percentile(sorted_lats, 0.95), 2) if sorted_lats else 0.0,
        "bypass_hits": total_bypass_hits,
        "total_calls": total_calls,
        "bypass_rate_pct": round((total_bypass_hits / max(total_calls, 1)) * 100.0, 1),
        "errors": total_errors,
        "by_category": by_cat,
        "case_details": case_list,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Benchmark System-1 deciders on tuned (8) and held-out (36) suites.")
    ap.add_argument("--reps", type=int, default=5, help="Full suite repetitions per backend (default 5).")
    ap.add_argument(
        "--backends",
        default="local-heuristic,hybrid,typesafe-jev,ollama",
        help="Comma-separated backends to evaluate.",
    )
    ap.add_argument("--ollama-model", default=None, help="Override Ollama model name (e.g. llama3.2:latest).")
    ap.add_argument("--hybrid-primary", default=None, help="Override hybrid primary backend (auto|typesafe-jev|ollama).")
    ap.add_argument("--out", default=None, help="Optional JSON output path.")
    args = ap.parse_args()

    cfg = load_config()
    if args.ollama_model:
        cfg["decider"]["ollama"]["model"] = args.ollama_model
    if args.hybrid_primary:
        cfg["decider"]["primary"] = args.hybrid_primary

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "bench_config.json"
        save_config(cfg, cfg_path)
        router = DecisionRouter(config_path=cfg_path)

        targets = [b.strip() for b in args.backends.split(",") if b.strip()]
        report: dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "reps": args.reps,
            "tuned_cases_count": len(BENCHMARK_CASES),
            "held_out_cases_count": len(HELD_OUT_CASES),
            "router_status": router.status(),
            "tuned": {},
            "held_out": {},
        }

        for bname in targets:
            print(f"[decider-bench] {bname}: tuned ({len(BENCHMARK_CASES)} cases x {args.reps} reps)...", flush=True)
            report["tuned"][bname] = run_suite_for_backend(router, bname, BENCHMARK_CASES, args.reps)
            print(f"[decider-bench] {bname}: held-out ({len(HELD_OUT_CASES)} cases x {args.reps} reps)...", flush=True)
            report["held_out"][bname] = run_suite_for_backend(router, bname, HELD_OUT_CASES, args.reps)

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Saved report to {out_p}", flush=True)

    # Compact summary to stdout
    for suite_name in ("tuned", "held_out"):
        print(f"\n=== {suite_name.upper()} SUITE ===", flush=True)
        for bname, res in report[suite_name].items():
            if res.get("skipped"):
                print(f"  {bname:16s}: SKIPPED ({res.get('reason')})", flush=True)
            else:
                print(
                    f"  {bname:16s} ({res['model']}): "
                    f"pass={res['median_passed']}/{res['cases']} ({res['median_accuracy_pct']}%, range {res['min_passed']}-{res['max_passed']}) | "
                    f"med={res['median_latency_ms']}ms avg={res['avg_latency_ms']}ms min={res['min_latency_ms']}ms max={res['max_latency_ms']}ms | "
                    f"bypass={res['bypass_hits']}/{res['total_calls']} ({res['bypass_rate_pct']}%) | err={res['errors']}",
                    flush=True,
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
