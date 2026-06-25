import os
import logging
from decimal import Decimal, ROUND_HALF_UP
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes, ConversationHandler
)
from supabase import create_client, Client
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ── Supabase client ──────────────────────────────────────────────────────────
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]
BOT_TOKEN    = os.environ["BOT_TOKEN"]
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# ── Conversation states ──────────────────────────────────────────────────────
(
    ADD_DESC, ADD_AMOUNT, ADD_PAYER, ADD_SPLIT_TYPE,
    ADD_PARTICIPANTS, ADD_ITEMIZED, ADD_TAX, ADD_CUSTOM,
    MEAL_DESC, MEAL_PAYER, MEAL_ITEMS, MEAL_TAX,
    MINE_DESC, MINE_AMOUNT, MINE_WHO,
    SETTLE_FROM, SETTLE_TO, SETTLE_CONFIRM,
) = range(18)

# ── Helpers ──────────────────────────────────────────────────────────────────

def round2(val) -> Decimal:
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def fmt(val) -> str:
    return f"RM {round2(val):.2f}"

def get_or_create_group(chat_id: int, chat_title: str) -> dict:
    res = supabase.table("groups").select("*").eq("chat_id", chat_id).execute()
    if res.data:
        return res.data[0]
    new = supabase.table("groups").insert({
        "chat_id": chat_id,
        "name": chat_title or "Trip"
    }).execute()
    return new.data[0]

def get_or_create_member(group_id: str, tg_user_id: int, name: str) -> dict:
    res = (supabase.table("members")
           .select("*")
           .eq("group_id", group_id)
           .eq("tg_user_id", tg_user_id)
           .execute())
    if res.data:
        # update name if changed
        if res.data[0]["name"] != name:
            supabase.table("members").update({"name": name}).eq("id", res.data[0]["id"]).execute()
        return res.data[0]
    new = supabase.table("members").insert({
        "group_id": group_id,
        "tg_user_id": tg_user_id,
        "name": name
    }).execute()
    return new.data[0]

def get_members(group_id: str) -> list[dict]:
    return supabase.table("members").select("*").eq("group_id", group_id).order("name").execute().data

def member_keyboard(members: list[dict], prefix: str = "payer") -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(m["name"], callback_data=f"{prefix}:{m['id']}")] for m in members]
    return InlineKeyboardMarkup(buttons)

def multi_select_keyboard(members: list[dict], selected: set, prefix: str = "part") -> InlineKeyboardMarkup:
    buttons = []
    for m in members:
        tick = "✅ " if m["id"] in selected else ""
        buttons.append([InlineKeyboardButton(f"{tick}{m['name']}", callback_data=f"{prefix}:{m['id']}")])
    buttons.append([InlineKeyboardButton("✔️ Done", callback_data=f"{prefix}:done")])
    return InlineKeyboardMarkup(buttons)

def tax_keyboard() -> InlineKeyboardMarkup:
    opts = [
        ("No tax (0%)", "0"),
        ("SST 6%", "0.06"),
        ("Service 10%", "0.10"),
        ("SST + Service 16%", "0.16"),
    ]
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"tax:{val}")] for label, val in opts])

def compute_net_balances(group_id: str) -> dict:
    """Returns {member_id: net_amount} positive=owed-to, negative=owes"""
    expenses = (supabase.table("expenses")
                .select("*, splits(*)")
                .eq("group_id", group_id)
                .eq("type", "shared")
                .execute().data)
    net = {}
    members = get_members(group_id)
    for m in members:
        net[m["id"]] = Decimal("0")
    for exp in expenses:
        payer = exp["payer_id"]
        net[payer] = net.get(payer, Decimal("0")) + round2(exp["amount"])
        for s in exp.get("splits", []):
            mid = s["member_id"]
            net[mid] = net.get(mid, Decimal("0")) - round2(s["amount"])
    return net

def simplify_debts(net: dict, members: list[dict]) -> list[dict]:
    """Greedy debt simplification → minimum transactions"""
    id_to_name = {m["id"]: m["name"] for m in members}
    creditors, debtors = [], []
    for mid, val in net.items():
        if val > Decimal("0.01"):
            creditors.append({"id": mid, "name": id_to_name.get(mid, "?"), "val": val})
        elif val < Decimal("-0.01"):
            debtors.append({"id": mid, "name": id_to_name.get(mid, "?"), "val": -val})
    creditors.sort(key=lambda x: -x["val"])
    debtors.sort(key=lambda x: -x["val"])
    transactions = []
    ci = di = 0
    while ci < len(creditors) and di < len(debtors):
        c, d = creditors[ci], debtors[di]
        amt = min(c["val"], d["val"])
        transactions.append({"from": d["name"], "from_id": d["id"], "to": c["name"], "to_id": c["id"], "amount": amt})
        c["val"] -= amt
        d["val"] -= amt
        if c["val"] < Decimal("0.01"): ci += 1
        if d["val"] < Decimal("0.01"): di += 1
    return transactions

# ── /start ───────────────────────────────────────────────────────────────────

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    group = get_or_create_group(chat.id, chat.title or "Trip")
    get_or_create_member(group["id"], user.id, user.first_name)
    await update.message.reply_text(
        f"🏔️ *Sabah Trip Expense Bot*\n\n"
        f"Welcome, {user.first_name}! You're registered.\n\n"
        f"*Commands:*\n"
        f"/add — Add a shared expense\n"
        f"/meal — Split a restaurant bill by order\n"
        f"/mine — Log a personal expense\n"
        f"/balances — See who owes who\n"
        f"/expenses — List all shared expenses\n"
        f"/settle — Mark a debt as paid\n"
        f"/mysummary — Your personal breakdown\n"
        f"/help — Show this menu",
        parse_mode="Markdown"
    )

async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await start(update, ctx)

# ── /add flow ────────────────────────────────────────────────────────────────

async def add_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await update.message.reply_text("What was this expense for?\n\nExample: *Dinner at Kota Kinabalu*", parse_mode="Markdown")
    return ADD_DESC

async def add_desc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["desc"] = update.message.text.strip()
    await update.message.reply_text(f"💰 How much did it cost? *(RM)*", parse_mode="Markdown")
    return ADD_AMOUNT

async def add_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        ctx.user_data["amount"] = float(update.message.text.strip().replace("RM", "").strip())
    except ValueError:
        await update.message.reply_text("❌ Please enter a valid number, e.g. `45.50`", parse_mode="Markdown")
        return ADD_AMOUNT
    chat = update.effective_chat
    user = update.effective_user
    group = get_or_create_group(chat.id, chat.title or "Trip")
    get_or_create_member(group["id"], user.id, user.first_name)
    ctx.user_data["group_id"] = group["id"]
    members = get_members(group["id"])
    ctx.user_data["members"] = members
    await update.message.reply_text("👤 Who paid?", reply_markup=member_keyboard(members, "payer"))
    return ADD_PAYER

async def add_payer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    payer_id = query.data.split(":")[1]
    ctx.user_data["payer_id"] = payer_id
    members = ctx.user_data["members"]
    payer_name = next((m["name"] for m in members if m["id"] == payer_id), "?")
    ctx.user_data["payer_name"] = payer_name
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚖️ Split equally", callback_data="split:equal")],
        [InlineKeyboardButton("👥 Paid for specific people", callback_data="split:specific")],
        [InlineKeyboardButton("✏️ Custom amounts", callback_data="split:custom")],
    ])
    await query.edit_message_text(
        f"Paid by *{payer_name}* ✅\n\nHow should this be split?",
        parse_mode="Markdown",
        reply_markup=keyboard
    )
    return ADD_SPLIT_TYPE

async def add_split_type(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    split = query.data.split(":")[1]
    ctx.user_data["split_type"] = split
    members = ctx.user_data["members"]

    if split == "equal":
        # pre-select all
        ctx.user_data["selected"] = {m["id"] for m in members}
        await query.edit_message_text(
            "Select who to include in the split:",
            reply_markup=multi_select_keyboard(members, ctx.user_data["selected"], "part")
        )
        return ADD_PARTICIPANTS

    elif split == "specific":
        ctx.user_data["selected"] = set()
        await query.edit_message_text(
            "Select who this covers *(besides the payer)*:",
            parse_mode="Markdown",
            reply_markup=multi_select_keyboard(members, ctx.user_data["selected"], "part")
        )
        return ADD_PARTICIPANTS

    elif split == "custom":
        ctx.user_data["custom_idx"] = 0
        ctx.user_data["custom_splits"] = {}
        m = members[0]
        await query.edit_message_text(f"Enter amount for *{m['name']}* (or 0 to skip):", parse_mode="Markdown")
        return ADD_CUSTOM

async def add_participants(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    action = parts[1]
    members = ctx.user_data["members"]

    if action == "done":
        selected = ctx.user_data["selected"]
        if not selected:
            await query.answer("Select at least one person!", show_alert=True)
            return ADD_PARTICIPANTS
        # add payer if specific
        if ctx.user_data["split_type"] == "specific":
            selected.add(ctx.user_data["payer_id"])
        await _save_equal_split(query, ctx, list(selected))
        return ConversationHandler.END
    else:
        mid = action
        if mid in ctx.user_data["selected"]:
            ctx.user_data["selected"].discard(mid)
        else:
            ctx.user_data["selected"].add(mid)
        await query.edit_message_reply_markup(
            reply_markup=multi_select_keyboard(members, ctx.user_data["selected"], "part")
        )
        return ADD_PARTICIPANTS

async def _save_equal_split(query_or_msg, ctx, selected_ids):
    amount = ctx.user_data["amount"]
    members = ctx.user_data["members"]
    selected = [m for m in members if m["id"] in selected_ids]
    share = round2(amount / len(selected))
    # fix rounding: give remainder to payer
    total_splits = share * len(selected)
    diff = round2(amount) - total_splits
    splits = [{"member_id": m["id"], "amount": float(share)} for m in selected]
    if diff != 0:
        splits[0]["amount"] = float(round2(splits[0]["amount"] + diff))

    exp = supabase.table("expenses").insert({
        "group_id": ctx.user_data["group_id"],
        "payer_id": ctx.user_data["payer_id"],
        "description": ctx.user_data["desc"],
        "amount": amount,
        "type": "shared",
        "split_mode": ctx.user_data.get("split_type", "equal"),
    }).execute().data[0]

    for s in splits:
        s["expense_id"] = exp["id"]
    supabase.table("splits").insert(splits).execute()

    lines = "\n".join(f"  • {m['name']}: {fmt(share)}" for m in selected)
    text = (
        f"✅ *{ctx.user_data['desc']}* — {fmt(amount)}\n"
        f"Paid by *{ctx.user_data['payer_name']}*\n\n"
        f"*Split:*\n{lines}"
    )
    if hasattr(query_or_msg, "edit_message_text"):
        await query_or_msg.edit_message_text(text, parse_mode="Markdown")
    else:
        await query_or_msg.reply_text(text, parse_mode="Markdown")

async def add_custom(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    members = ctx.user_data["members"]
    idx = ctx.user_data["custom_idx"]
    try:
        val = float(update.message.text.strip().replace("RM", "").strip())
    except ValueError:
        await update.message.reply_text("❌ Enter a number please.")
        return ADD_CUSTOM

    m = members[idx]
    if val > 0:
        ctx.user_data["custom_splits"][m["id"]] = val
    ctx.user_data["custom_idx"] += 1

    if ctx.user_data["custom_idx"] < len(members):
        nxt = members[ctx.user_data["custom_idx"]]
        await update.message.reply_text(f"Enter amount for *{nxt['name']}* (or 0 to skip):", parse_mode="Markdown")
        return ADD_CUSTOM

    # validate
    total = float(round2(sum(ctx.user_data["custom_splits"].values())))
    expected = float(round2(ctx.user_data["amount"]))
    if abs(total - expected) > 0.02:
        await update.message.reply_text(
            f"❌ Amounts add up to {fmt(total)} but expense is {fmt(expected)}.\n"
            f"Difference: {fmt(abs(total - expected))}. Restart with /add."
        )
        return ConversationHandler.END

    splits = [{"member_id": mid, "amount": amt} for mid, amt in ctx.user_data["custom_splits"].items()]
    exp = supabase.table("expenses").insert({
        "group_id": ctx.user_data["group_id"],
        "payer_id": ctx.user_data["payer_id"],
        "description": ctx.user_data["desc"],
        "amount": ctx.user_data["amount"],
        "type": "shared",
        "split_mode": "custom",
    }).execute().data[0]
    for s in splits:
        s["expense_id"] = exp["id"]
    supabase.table("splits").insert(splits).execute()

    members_map = {m["id"]: m["name"] for m in members}
    lines = "\n".join(f"  • {members_map[mid]}: {fmt(amt)}" for mid, amt in ctx.user_data["custom_splits"].items())
    await update.message.reply_text(
        f"✅ *{ctx.user_data['desc']}* — {fmt(ctx.user_data['amount'])}\n"
        f"Paid by *{ctx.user_data['payer_name']}*\n\n*Split:*\n{lines}",
        parse_mode="Markdown"
    )
    return ConversationHandler.END

# ── /meal flow ───────────────────────────────────────────────────────────────

async def meal_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await update.message.reply_text(
        "🍽️ *Restaurant itemized split*\n\nWhat restaurant / meal is this?",
        parse_mode="Markdown"
    )
    return MEAL_DESC

async def meal_desc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["desc"] = update.message.text.strip()
    chat = update.effective_chat
    user = update.effective_user
    group = get_or_create_group(chat.id, chat.title or "Trip")
    get_or_create_member(group["id"], user.id, user.first_name)
    ctx.user_data["group_id"] = group["id"]
    members = get_members(group["id"])
    ctx.user_data["members"] = members
    ctx.user_data["items"] = []
    await update.message.reply_text("👤 Who paid the full bill?", reply_markup=member_keyboard(members, "mealpayer"))
    return MEAL_PAYER

async def meal_payer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    payer_id = query.data.split(":")[1]
    ctx.user_data["payer_id"] = payer_id
    members = ctx.user_data["members"]
    payer_name = next((m["name"] for m in members if m["id"] == payer_id), "?")
    ctx.user_data["payer_name"] = payer_name
    names = ", ".join(m["name"] for m in members)
    await query.edit_message_text(
        f"Paid by *{payer_name}* ✅\n\n"
        f"Now enter each person's order, one per message:\n"
        f"`Name  item name  price`\n\n"
        f"Example:\n`Ahmad  Ikan Bakar  35`\n`Bella  Ayam Penyet  22`\n\n"
        f"Members: {names}\n\n"
        f"Type `done` when finished.",
        parse_mode="Markdown"
    )
    return MEAL_ITEMS

async def meal_items(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if text.lower() == "done":
        if not ctx.user_data["items"]:
            await update.message.reply_text("❌ Add at least one item first.")
            return MEAL_ITEMS
        subtotal = sum(i["price"] for i in ctx.user_data["items"])
        lines = "\n".join(f"  • {i['name']}: {i['item']} — {fmt(i['price'])}" for i in ctx.user_data["items"])
        await update.message.reply_text(
            f"📋 *Items so far:*\n{lines}\n\nSubtotal: {fmt(subtotal)}\n\nSelect tax/service charge:",
            parse_mode="Markdown",
            reply_markup=tax_keyboard()
        )
        return MEAL_TAX

    # parse: Name  Item Name  price
    parts = text.rsplit(None, 1)
    if len(parts) < 2:
        await update.message.reply_text("❌ Format: `Name  Item  Price`\nExample: `Ahmad Ikan Bakar 35`", parse_mode="Markdown")
        return MEAL_ITEMS
    try:
        price = float(parts[1])
    except ValueError:
        await update.message.reply_text("❌ Price must be a number. Example: `Bella Ayam Penyet 22`", parse_mode="Markdown")
        return MEAL_ITEMS

    name_item = parts[0].strip()
    members = ctx.user_data["members"]
    # match member name (first word or full match)
    matched_member = None
    for m in members:
        if name_item.lower().startswith(m["name"].lower()):
            matched_member = m
            item_name = name_item[len(m["name"]):].strip() or "order"
            break
    if not matched_member:
        member_names = ", ".join(m["name"] for m in members)
        await update.message.reply_text(
            f"❌ Couldn't match a member name. Known names: {member_names}\n"
            f"Format: `Name  Item  Price`",
            parse_mode="Markdown"
        )
        return MEAL_ITEMS

    ctx.user_data["items"].append({
        "member_id": matched_member["id"],
        "name": matched_member["name"],
        "item": item_name,
        "price": price
    })
    running = sum(i["price"] for i in ctx.user_data["items"])
    await update.message.reply_text(f"✅ Added. Running subtotal: {fmt(running)}\n\nContinue adding or type `done`.", parse_mode="Markdown")
    return MEAL_ITEMS

async def meal_tax(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    tax_rate = float(query.data.split(":")[1])
    ctx.user_data["tax_rate"] = tax_rate

    items = ctx.user_data["items"]
    subtotal = sum(i["price"] for i in items)
    total = round2(subtotal * (1 + tax_rate))
    tax_amt = round2(subtotal * tax_rate)

    # proportional split
    splits_map = {}
    for i in items:
        share = round2(i["price"] / subtotal * float(total))
        splits_map[i["member_id"]] = splits_map.get(i["member_id"], Decimal("0")) + share

    # fix rounding difference
    diff = total - sum(splits_map.values())
    if diff != 0:
        first_key = next(iter(splits_map))
        splits_map[first_key] += diff

    members = ctx.user_data["members"]
    id_to_name = {m["id"]: m["name"] for m in members}

    exp = supabase.table("expenses").insert({
        "group_id": ctx.user_data["group_id"],
        "payer_id": ctx.user_data["payer_id"],
        "description": ctx.user_data["desc"],
        "amount": float(total),
        "type": "shared",
        "split_mode": "itemized",
        "tax_rate": tax_rate,
    }).execute().data[0]

    split_rows = [{"expense_id": exp["id"], "member_id": mid, "amount": float(amt)} for mid, amt in splits_map.items()]
    supabase.table("splits").insert(split_rows).execute()

    lines = "\n".join(f"  • {id_to_name.get(mid,'?')}: {fmt(amt)}" for mid, amt in splits_map.items())
    tax_label = f"{int(tax_rate*100)}% tax = {fmt(tax_amt)}" if tax_rate > 0 else "No tax"
    await query.edit_message_text(
        f"✅ *{ctx.user_data['desc']}* — {fmt(total)}\n"
        f"Paid by *{ctx.user_data['payer_name']}*\n"
        f"Subtotal: {fmt(subtotal)} + {tax_label}\n\n"
        f"*Each person pays:*\n{lines}",
        parse_mode="Markdown"
    )
    return ConversationHandler.END

# ── /mine flow ───────────────────────────────────────────────────────────────

async def mine_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await update.message.reply_text("👤 What did you spend on? *(personal only)*", parse_mode="Markdown")
    return MINE_DESC

async def mine_desc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["desc"] = update.message.text.strip()
    await update.message.reply_text("💰 How much? *(RM)*", parse_mode="Markdown")
    return MINE_AMOUNT

async def mine_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        ctx.user_data["amount"] = float(update.message.text.strip().replace("RM", "").strip())
    except ValueError:
        await update.message.reply_text("❌ Enter a valid number.")
        return MINE_AMOUNT
    chat = update.effective_chat
    user = update.effective_user
    group = get_or_create_group(chat.id, chat.title or "Trip")
    get_or_create_member(group["id"], user.id, user.first_name)
    ctx.user_data["group_id"] = group["id"]
    members = get_members(group["id"])
    ctx.user_data["members"] = members
    await update.message.reply_text("Who is this for?", reply_markup=member_keyboard(members, "minewho"))
    return MINE_WHO

async def mine_who(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    member_id = query.data.split(":")[1]
    members = ctx.user_data["members"]
    name = next((m["name"] for m in members if m["id"] == member_id), "?")
    supabase.table("expenses").insert({
        "group_id": ctx.user_data["group_id"],
        "payer_id": member_id,
        "description": ctx.user_data["desc"],
        "amount": ctx.user_data["amount"],
        "type": "personal",
        "split_mode": "personal",
    }).execute()
    await query.edit_message_text(
        f"✅ Personal expense saved!\n\n"
        f"*{name}*: {ctx.user_data['desc']} — {fmt(ctx.user_data['amount'])}\n"
        f"_(Only visible in /mysummary)_",
        parse_mode="Markdown"
    )
    return ConversationHandler.END

# ── /balances ────────────────────────────────────────────────────────────────

async def balances(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    group = get_or_create_group(chat.id, chat.title or "Trip")
    get_or_create_member(group["id"], user.id, user.first_name)
    members = get_members(group["id"])
    if not members:
        await update.message.reply_text("No members yet. Everyone use /start first!")
        return
    net = compute_net_balances(group["id"])
    txns = simplify_debts(net, members)
    id_to_name = {m["id"]: m["name"] for m in members}

    if not txns:
        await update.message.reply_text("🎉 Everyone is settled up!")
        return

    settle_lines = "\n".join(f"  💸 *{t['from']}* → *{t['to']}*: {fmt(t['amount'])}" for t in txns)
    net_lines = []
    for m in members:
        n = net.get(m["id"], Decimal("0"))
        if n > Decimal("0.01"):
            net_lines.append(f"  ✅ {m['name']}: gets back {fmt(n)}")
        elif n < Decimal("-0.01"):
            net_lines.append(f"  🔴 {m['name']}: owes {fmt(-n)}")
        else:
            net_lines.append(f"  ⚪ {m['name']}: settled")

    await update.message.reply_text(
        f"⚖️ *Balances — {group['name']}*\n\n"
        f"*Individual net:*\n" + "\n".join(net_lines) + "\n\n"
        f"*Settle up ({len(txns)} transfer{'s' if len(txns)!=1 else ''}):*\n{settle_lines}",
        parse_mode="Markdown"
    )

# ── /expenses ─────────────────────────────────────────────────────────────────

async def expenses(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    group = get_or_create_group(chat.id, chat.title or "Trip")
    get_or_create_member(group["id"], user.id, user.first_name)
    members = get_members(group["id"])
    id_to_name = {m["id"]: m["name"] for m in members}

    exps = (supabase.table("expenses")
            .select("*")
            .eq("group_id", group["id"])
            .eq("type", "shared")
            .order("created_at", desc=True)
            .limit(20)
            .execute().data)

    if not exps:
        await update.message.reply_text("No shared expenses yet. Use /add to add one!")
        return

    total = sum(e["amount"] for e in exps)
    lines = []
    for e in exps:
        payer = id_to_name.get(e["payer_id"], "?")
        lines.append(f"• *{e['description']}* — {fmt(e['amount'])} _(paid by {payer})_")

    await update.message.reply_text(
        f"🧾 *Shared expenses* ({len(exps)} total — {fmt(total)})\n\n" + "\n".join(lines),
        parse_mode="Markdown"
    )

# ── /settle flow ──────────────────────────────────────────────────────────────

async def settle_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    chat = update.effective_chat
    user = update.effective_user
    group = get_or_create_group(chat.id, chat.title or "Trip")
    get_or_create_member(group["id"], user.id, user.first_name)
    ctx.user_data["group_id"] = group["id"]
    members = get_members(group["id"])
    ctx.user_data["members"] = members
    await update.message.reply_text("Who is *paying*?", parse_mode="Markdown", reply_markup=member_keyboard(members, "sfrom"))
    return SETTLE_FROM

async def settle_from(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    ctx.user_data["settle_from_id"] = query.data.split(":")[1]
    members = ctx.user_data["members"]
    from_name = next((m["name"] for m in members if m["id"] == ctx.user_data["settle_from_id"]), "?")
    ctx.user_data["settle_from_name"] = from_name
    others = [m for m in members if m["id"] != ctx.user_data["settle_from_id"]]
    await query.edit_message_text(f"*{from_name}* is paying. Who are they paying?", parse_mode="Markdown", reply_markup=member_keyboard(others, "sto"))
    return SETTLE_TO

async def settle_to(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    ctx.user_data["settle_to_id"] = query.data.split(":")[1]
    members = ctx.user_data["members"]
    to_name = next((m["name"] for m in members if m["id"] == ctx.user_data["settle_to_id"]), "?")
    ctx.user_data["settle_to_name"] = to_name
    net = compute_net_balances(ctx.user_data["group_id"])
    suggested = net.get(ctx.user_data["settle_to_id"], Decimal("0"))
    ctx.user_data["suggested_amount"] = float(suggested)
    await query.edit_message_text(
        f"*{ctx.user_data['settle_from_name']}* → *{to_name}*\n\n"
        f"Suggested amount: *{fmt(suggested)}*\n\n"
        f"How much are they paying? (type amount or reply `ok` to use suggested)",
        parse_mode="Markdown"
    )
    return SETTLE_CONFIRM

async def settle_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip().lower()
    if text in ("ok", "yes", "y"):
        amount = ctx.user_data["suggested_amount"]
    else:
        try:
            amount = float(text.replace("rm", "").strip())
        except ValueError:
            await update.message.reply_text("❌ Enter a number or `ok`.")
            return SETTLE_CONFIRM

    supabase.table("settlements").insert({
        "group_id": ctx.user_data["group_id"],
        "from_member_id": ctx.user_data["settle_from_id"],
        "to_member_id": ctx.user_data["settle_to_id"],
        "amount": amount,
    }).execute()

    await update.message.reply_text(
        f"✅ Recorded! *{ctx.user_data['settle_from_name']}* paid *{ctx.user_data['settle_to_name']}* {fmt(amount)}",
        parse_mode="Markdown"
    )
    return ConversationHandler.END

# ── /mysummary ────────────────────────────────────────────────────────────────

async def mysummary(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    group = get_or_create_group(chat.id, chat.title or "Trip")
    member = get_or_create_member(group["id"], user.id, user.first_name)
    mid = member["id"]

    personal = (supabase.table("expenses")
                .select("*")
                .eq("group_id", group["id"])
                .eq("payer_id", mid)
                .eq("type", "personal")
                .execute().data)

    splits = (supabase.table("splits")
              .select("*, expenses(*)")
              .eq("member_id", mid)
              .execute().data)

    personal_total = sum(e["amount"] for e in personal)
    shared_total = sum(s["amount"] for s in splits if s.get("expenses", {}).get("type") == "shared")

    personal_lines = "\n".join(f"  • {e['description']}: {fmt(e['amount'])}" for e in personal) or "  None"
    shared_lines = "\n".join(
        f"  • {s['expenses']['description']}: {fmt(s['amount'])}"
        for s in splits if s.get("expenses", {}).get("type") == "shared"
    ) or "  None"

    await update.message.reply_text(
        f"📊 *{user.first_name}'s summary*\n\n"
        f"*Personal expenses:* {fmt(personal_total)}\n{personal_lines}\n\n"
        f"*Your share of group bills:* {fmt(shared_total)}\n{shared_lines}\n\n"
        f"*Total trip spending: {fmt(personal_total + shared_total)}*",
        parse_mode="Markdown"
    )

# ── Cancel ────────────────────────────────────────────────────────────────────

async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await update.message.reply_text("❌ Cancelled.")
    return ConversationHandler.END

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    app = Application.builder().token(BOT_TOKEN).build()

    add_conv = ConversationHandler(
        entry_points=[CommandHandler("add", add_start)],
        states={
            ADD_DESC:         [MessageHandler(filters.TEXT & ~filters.COMMAND, add_desc)],
            ADD_AMOUNT:       [MessageHandler(filters.TEXT & ~filters.COMMAND, add_amount)],
            ADD_PAYER:        [CallbackQueryHandler(add_payer, pattern="^payer:")],
            ADD_SPLIT_TYPE:   [CallbackQueryHandler(add_split_type, pattern="^split:")],
            ADD_PARTICIPANTS: [CallbackQueryHandler(add_participants, pattern="^part:")],
            ADD_CUSTOM:       [MessageHandler(filters.TEXT & ~filters.COMMAND, add_custom)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    meal_conv = ConversationHandler(
        entry_points=[CommandHandler("meal", meal_start)],
        states={
            MEAL_DESC:  [MessageHandler(filters.TEXT & ~filters.COMMAND, meal_desc)],
            MEAL_PAYER: [CallbackQueryHandler(meal_payer, pattern="^mealpayer:")],
            MEAL_ITEMS: [MessageHandler(filters.TEXT & ~filters.COMMAND, meal_items)],
            MEAL_TAX:   [CallbackQueryHandler(meal_tax, pattern="^tax:")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    mine_conv = ConversationHandler(
        entry_points=[CommandHandler("mine", mine_start)],
        states={
            MINE_DESC:   [MessageHandler(filters.TEXT & ~filters.COMMAND, mine_desc)],
            MINE_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, mine_amount)],
            MINE_WHO:    [CallbackQueryHandler(mine_who, pattern="^minewho:")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    settle_conv = ConversationHandler(
        entry_points=[CommandHandler("settle", settle_start)],
        states={
            SETTLE_FROM:    [CallbackQueryHandler(settle_from, pattern="^sfrom:")],
            SETTLE_TO:      [CallbackQueryHandler(settle_to, pattern="^sto:")],
            SETTLE_CONFIRM: [MessageHandler(filters.TEXT & ~filters.COMMAND, settle_confirm)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("balances", balances))
    app.add_handler(CommandHandler("expenses", expenses))
    app.add_handler(CommandHandler("mysummary", mysummary))
    app.add_handler(add_conv)
    app.add_handler(meal_conv)
    app.add_handler(mine_conv)
    app.add_handler(settle_conv)

    logger.info("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()