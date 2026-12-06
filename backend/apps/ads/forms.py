from django import forms


class PollForm(forms.Form):
    option = forms.ModelChoiceField(queryset=None, widget=forms.RadioSelect, empty_label=None,
                                    error_messages={"required": "Choose an answer to continue.",
                                                    "invalid_choice": "Choose an answer to continue."})

    def __init__(self, *args, campaign, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["option"].queryset = campaign.options.all()
        self.fields["option"].label = campaign.poll_question
