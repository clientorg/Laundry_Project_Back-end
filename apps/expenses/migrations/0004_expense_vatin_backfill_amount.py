from django.db import migrations, models


def backfill_expense_amount(apps, schema_editor):
    Expense = apps.get_model("expenses", "Expense")
    for exp in Expense.objects.all():
        updated = False
        if (not exp.amount_ex_vat or exp.amount_ex_vat == 0) and exp.amount:
            exp.amount_ex_vat = exp.amount
            updated = True
        if (not exp.amount or exp.amount == 0) and exp.total_incl_vat:
            exp.amount = exp.total_incl_vat
            updated = True
        elif (not exp.amount or exp.amount == 0) and exp.amount_ex_vat:
            exp.amount = exp.amount_ex_vat + (exp.vat_amount or 0)
            exp.total_incl_vat = exp.amount
            updated = True
        if updated:
            exp.save(update_fields=["amount", "amount_ex_vat", "total_incl_vat"])


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("expenses", "0003_expense_gl_account"),
    ]

    operations = [
        migrations.AddField(
            model_name="expense",
            name="vatin",
            field=models.CharField(blank=True, max_length=50, null=True),
        ),
        migrations.RunPython(backfill_expense_amount, noop_reverse),
    ]
