from pyquickbase import read_formula

use = read_formula(
    'If([Hours] > 8, "Long: [Title]", ToText([_FID_7]))'
)
print(sorted(use.fields), sorted(use.field_ids))
print(sorted(use.functions))
