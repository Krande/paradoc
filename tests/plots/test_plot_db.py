"""Unit tests for plot functionality in Paradoc."""

import shutil
import tempfile
from pathlib import Path

import pandas as pd
import pytest

from paradoc.db import (
    DbManager,
    PlotAnnotation,
    PlotData,
    custom_function_to_plot_data,
    dataframe_to_plot_data,
    parse_plot_reference,
)
from paradoc.db.plot_renderer import PlotRenderer


class TestPlotData:
    """Test PlotData model."""

    def test_plot_data_key_validation(self):
        """Test that plot key validation rejects __ markers."""
        with pytest.raises(ValueError, match="should not contain __ markers"):
            PlotData(key="__invalid__", plot_type="line", data={}, caption="Invalid")


class TestPlotAnnotation:
    """Test PlotAnnotation parsing."""

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("{plt:width:800}", {"width": 800, "height": None, "no_caption": False}),
            ("{plt:height:600}", {"width": None, "height": 600}),
            ("{plt:width:800;height:600}", {"width": 800, "height": 600}),
            ("{plt:nocaption}", {"no_caption": True}),
            ("{plt:format:svg}", {"format": "svg"}),
            ("{plt:width:1024;height:768;format:png}", {"width": 1024, "height": 768, "format": "png"}),
        ],
    )
    def test_parse_annotation(self, text, expected):
        annotation = PlotAnnotation.from_annotation_string(text)
        for name, value in expected.items():
            assert getattr(annotation, name) == value


class TestPlotUtilities:
    """Test plot utility functions."""

    def test_dataframe_to_plot_data(self):
        """Test converting DataFrame to PlotData."""
        df = pd.DataFrame({"x": [1, 2, 3, 4], "y": [2, 4, 6, 8]})

        plot = dataframe_to_plot_data(
            key="df_plot", df=df, plot_type="line", caption="DataFrame Plot", width=700, height=500
        )

        assert plot.key == "df_plot"
        assert plot.plot_type == "line"
        assert plot.caption == "DataFrame Plot"
        assert plot.width == 700
        assert plot.height == 500
        assert "columns" in plot.data
        assert "data" in plot.data
        assert plot.data["columns"] == ["x", "y"]

    def test_custom_function_to_plot_data(self):
        """Test creating PlotData for custom function."""
        plot = custom_function_to_plot_data(
            key="custom_func_plot",
            function_name="my_plotting_function",
            caption="Custom Function Plot",
            data={"param1": 10, "param2": 20},
        )

        assert plot.key == "custom_func_plot"
        assert plot.plot_type == "custom"
        assert plot.custom_function_name == "my_plotting_function"
        assert plot.data == {"param1": 10, "param2": 20}

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("{{__my_plot__}}", None),
            ("{{__my_plot__}}{plt:width:800}", {"width": 800}),
            (
                "{{__my_plot__}}{plt:width:1024;height:768;nocaption}",
                {"width": 1024, "height": 768, "no_caption": True},
            ),
        ],
    )
    def test_parse_plot_reference(self, text, expected):
        key, annotation = parse_plot_reference(text)
        assert key == "my_plot"
        if expected is None:
            assert annotation is None
        else:
            for name, value in expected.items():
                assert getattr(annotation, name) == value


class TestDbManagerPlots:
    """Test DbManager plot operations."""

    def setup_method(self):
        """Set up test database."""
        self.test_dir = Path(tempfile.mkdtemp())
        self.db_path = self.test_dir / "test.db"
        self.db_manager = DbManager(self.db_path)

    def teardown_method(self):
        """Clean up test database."""
        self.db_manager.close()
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)

    def test_add_and_get_plot(self):
        """Test adding and retrieving a plot."""
        plot = PlotData(
            key="test_plot",
            plot_type="line",
            data={"x": [1, 2, 3], "y": [4, 5, 6]},
            caption="Test Plot",
            width=800,
            height=600,
            metadata={"source": "test_suite", "version": "1.0"},
        )

        # Add plot
        self.db_manager.add_plot(plot)

        # Retrieve plot
        retrieved = self.db_manager.get_plot("test_plot")

        assert retrieved is not None
        assert retrieved.key == "test_plot"
        assert retrieved.plot_type == "line"
        assert retrieved.caption == "Test Plot"
        assert retrieved.width == 800
        assert retrieved.height == 600
        assert retrieved.data == {"x": [1, 2, 3], "y": [4, 5, 6]}
        assert retrieved.metadata == {"source": "test_suite", "version": "1.0"}

    def test_list_plots(self):
        """Test listing all plots."""
        # Add multiple plots
        for i in range(3):
            plot = PlotData(key=f"plot_{i}", plot_type="bar", data={}, caption=f"Plot {i}")
            self.db_manager.add_plot(plot)

        # List plots
        plot_keys = self.db_manager.list_plots()

        assert len(plot_keys) == 3
        assert "plot_0" in plot_keys
        assert "plot_1" in plot_keys
        assert "plot_2" in plot_keys

    def test_update_plot(self):
        """Test updating an existing plot."""
        # Add plot
        plot = PlotData(key="update_test", plot_type="line", data={"x": [1, 2]}, caption="Original Caption")
        self.db_manager.add_plot(plot)

        # Update plot
        updated_plot = PlotData(
            key="update_test", plot_type="bar", data={"x": [1, 2, 3, 4]}, caption="Updated Caption", width=1000
        )
        self.db_manager.add_plot(updated_plot)

        # Retrieve and verify
        retrieved = self.db_manager.get_plot("update_test")
        assert retrieved.plot_type == "bar"
        assert retrieved.caption == "Updated Caption"
        assert retrieved.width == 1000
        assert len(retrieved.data["x"]) == 4

    def test_delete_plot(self):
        """Test deleting a plot; a key that was never stored reads as None too."""
        assert self.db_manager.get_plot("nonexistent") is None

        # Add plot
        plot = PlotData(key="delete_test", plot_type="scatter", data={}, caption="To Be Deleted")
        self.db_manager.add_plot(plot)

        # Verify it exists
        assert self.db_manager.get_plot("delete_test") is not None

        # Delete plot
        self.db_manager.delete_plot("delete_test")

        # Verify it's gone
        assert self.db_manager.get_plot("delete_test") is None


class TestPlotRenderer:
    """Test PlotRenderer functionality."""

    def setup_method(self):
        """Set up test renderer."""
        self.renderer = PlotRenderer()

    def test_register_custom_function(self):
        """Test registering a custom plotting function."""

        def my_custom_plot(data):
            import plotly.graph_objects as go

            return go.Figure()

        self.renderer.register_custom_function("my_plot", my_custom_plot)
        assert "my_plot" in self.renderer._custom_functions


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
