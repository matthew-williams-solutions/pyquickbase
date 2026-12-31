from pyquickbase import read_formula

use = read_formula('Size(GetRecords("{7.EX.1}"))')
if use.reads_other_records:
    print(use.reads_other_records)
owner = read_formula("ToText([Record Owner])")
print(owner.may_show_emails(await tasks.fields()))
